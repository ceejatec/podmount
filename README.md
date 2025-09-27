# Sharable, host-based cache directories for Kubernetes

The goal of this code is to provide re-usable caches for
Kubernetes-based Jenkins agents. Since the Kubernetes plugin for Jenkins
starts a new pod per job, it is important to pre-populate those pods
with various caches such that hundreds of megabytes doesn't need to be
redundantly downloaded for every job.

## Assumptions

* Cache directories are largely cumulative
* Cache directories are *not* generally writable by multiple clients at the same time
* Any cached file will be the same regardless of what agent generated it

This covers eg. `.cbdepcache` and `.cbdepscache`, `.m2/repository`, Go's
package cache, and more.

## Goals

* We want a persistent cache directory per host - unlike in our Docker
  Swarm deployments, one host may run multiple agent containers at once;
  and multiple different agent images may run on each host
* We want each agent to see its own "view" of the cache directory - ie,
  writes to the same cache in multiple agents will be invisible to each
  other
* However we want any newly-cached files to get written back to the
  persistent host cache so that future agents will see them

## Implementation Overview

The key technological trick for this implementation is *overlay mounts*.
This allows us to have a persistent host-based cache directory, and give
each agent its own writable view of that cache directory.

Getting this to work in the context of a Kubernetes pod is tricky. [This
blog
post](https://itnext.io/using-overlay-mounts-with-kubernetes-960375c05959)
describes a technique that uses a setup container in each pod to create
the overlay mounts. By using Bidirectional mount-propogation between the
setup and agent containers, this overlay mount is then reflected in the
agent container.

The setup container also sleeps while the agent is running, and wakes up
when the pod is killed (via a `preStop` hook) so it can unmount the
overlay mounts. This is necessary as Kubernetes will refuse to terminate
the container if there's a new mount active. This is also when any new
files added to the cache during the agent's run are propagated back to
the persistent host cache, which will be detailed later.

In order to mount/unmount overlays, the setup container needs to be
*privileged*. However the agent container does not.

## Implementation Details: Pod Containers

The Pod must comprise two containers:

1. One named `setup`, which is running the image
   `couchbasebuild/k8s-cache-setup`. This contains the script which
   implements the mechanism described herein.

2. One named `agent`, which must meet the requirements of the Jenkins
   Kubernetes plugin: include a supported JDK; download the `agent.jar`
   and run it with the appropriate arguments; etc. If using the
   [Universal
   Entrypoint](https://github.com/couchbase/build-infra/tree/master/docker/entrypoint),
   the plugin `jenkins/kubernetes` implements this.

## Implementation Details: Pod Volumes

Each pod makes use of an assortment of volumes, each with several
required characteristics. These requirements are validated by the setup
container script before creating overlay mounts.

### Host-mounted cache repository

There is a single volume named `host-cache` which is a `hostPath` volume
of type `DirectoryOrCreate`. This corresponds to a single directory on
the Kubernetes host, conventionally `/home/couchbase/k8scache`. This
directory contains one subdirectory for each shared cache, which will be
created as necessary. These will be the "lower" directories for the
overlay mounts.

This volume is only mounted to the setup container, at the path
`/host-cache`.

### Working volume

There is a single volume named `overlay-data` which is an `emptyDir`
volume. This contains one subdirectory for each shared cache, which will
be created as necessary. Each of those subdirectories stores the "upper"
and "work" directories for the corresponding overlay mounts.

This volume is only mounted to the setup container, at the path
`/overlay-data`. This volume is only necessary because the overly mount
implementation in the kernel requires that the "upper" directory exist
in a standard host directory - `emptyDir` volumes are ephemeral, but
they are mounted from random locations on the host.

### Per-cache volumes

There is one `emptyDir` volume for each cache desired in the pod. Each
of these must be named `<cachename>-shared-mount`. As the name implies,
these volumes must be mounted both into the setup container and the agent
container.

In the setup container, this must be mounted at the path
`/overlay-data/<cachename>/mnt`. Crucially, this mount must specify
`mountPropagation: Bidirectional` to allow mounting changes to be
propagated to the host and thence to the agent container.

In the agent container, this should be mounted at the path that the
agent expects to find the corresponding cached data. For instance, the
volume `cbdepcache-shared-mount` should be mounted at
`/home/couchbase/.cbdepcache`.

### Shared status volume

There is single volume named `shared-status` which is `emptyDir` volume.
This volume must be mounted at the path `/shared-status` in both the
setup and agent containers.

The setup container will create a file `/shared-status/setup_complete`
when all the overlay mounts are created. The agent container should have
a `readinessProbe` which waits for this file to exist; this prevents the
agent from starting any work before all the overlay mounts are ready.

## Implementation Details: Other Kubernetes configuration

### ServiceAccount

Since the setup container runs a script that accesses the Kubernetes API,
the pod must be configured to run as a `ServiceAccount` with appropriate
permissions. You need to create a `Role` that has access to use the
verbs `get` and `list` on the resource `pods`, and create a
`RoleBinding` associating that `Role` with the `ServiceAccount`. All
three of those, along with the `Pod` itself, must be in the same
Kubernetes namespace as defined in the Cloud at the Jenkins level.

### Working Directory

The Jenkins plugin creates the `workspace` directory in the current
working directory, so the agent container in the Pod must have a
`workingDirectory` that is writable by the default user of the container
image. Usually this will be `/home/couchbase/jenkins`.

### Container user IDs

The setup container must run UID 0 (`root`) so it can perform mount /
unmount operations.

The script in the setup container will ensure all mounted cache
directories are owned by user ID 1000 and group ID 1000. The agent
container process should run as that user/group, either by specifying it
explicitly in the Pod definition or by having it as the default `USER`
in the Dockerfile.

## Implementation Details: setup container script

The script running in the setup container orchestrates all the activities
to create, mount, and persist a dynamic set of host-based cached
directories.

### Pod creation time

When the setup container starts, the script is invoked with the argument
`startup`. Itwill use the Kubernetes API to introspect all volumes that
are available in the pod. In particular, it looks for all volumes that
are named `<cachename>-shared-mount`. For each of these, it will manage
a cache named `<cachename>`.

1. If the host-mounted directory `/host-cache/<cachename>` does not
   exist, the script will create it and `chown` it to 1000:1000.

1. It will create overlay working directories named `upper` and `work`
   underneath `/overlay-data/<cachename>` and `chown` them to 1000:1000.
   (Experimentally it seems to be the ownership of the `upper` directory
   which dominates in determining the ownership of the overlay mounted
   directory in the agent container, but it seems reasonable to have all
   related working dirs as well as the host-mounted persistent cache dir
   owned the same way.)

1. It will run the necessary `mount -t overlay ...` command to create an
   overlay mount at `/overlay-data/<cachename>/mnt` - note that this is
   the path that the `<cachename>-shared-mount` volume is mounted into
   the setup container by the pod spec, with Bidirectional mount
   propagation.

Once all mounts are created, it touches the file
`/shared-status/setup_complete` to alert the agent container that it may
begin processing. The script then sleeps indefinitely to prevent the
setup container from exiting.

### Pod termination time

The pod spec has a `preStop` lifecycle hook which re-invokes the script
with the argument `shutdown`. When invoked this way, the script will
iterate through the `<cachename>` directories under `/overlay-data` and
unmount the `mnt` directory in each.

### Other volumes

- secrets configmap stuff

## TODO

- implement copy-stuff-to-persistent-cache-on-shutdown

- implement script to generate Pod specs for given cache loadouts

- figure out the 30-second Terminating stuff...
