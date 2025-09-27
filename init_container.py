#!/usr/bin/env -S uv run --script

# /// script
# dependencies = [
#   "kubernetes"
# ]
# ///
"""
Init container script for managing overlay mounts for Kubernetes pod caches.

This script handles:
- Pod creation time: Creates overlay mounts for shared cache directories
- Pod termination time: Unmounts overlay mounts during pod shutdown

Usage:
    python3 init_container.py startup   # Called when pod starts
    python3 init_container.py shutdown  # Called during pod termination (preStop hook)
"""

import sys
import os
import subprocess
import time
import signal
from pathlib import Path
from kubernetes import client, config
import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

class InitContainerManager:
    def __init__(self):
        self.host_cache_path = Path("/host-cache")
        self.overlay_data_path = Path("/overlay-data")
        self.shared_status_path = Path("/shared-status")
        self.setup_complete_file = self.shared_status_path / "setup_complete"

    def connect_to_k8s(self):
        """Connect to Kubernetes API"""
        try:
            # Try in-cluster config first (when running in pod)
            config.load_incluster_config()
            logger.info("Loaded in-cluster Kubernetes configuration")
        except config.ConfigException:
            try:
                # Fall back to kubeconfig (for development/testing)
                config.load_kube_config()
                logger.info("Loaded kubeconfig configuration")
            except config.ConfigException as e:
                logger.error(f"Failed to load Kubernetes configuration: {e}")
                raise

    def get_current_pod(self):
        """Get the current pod instance"""
        try:
            # Read namespace from service account
            with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace", "r") as f:
                namespace = f.read().strip()

            # Get pod name from hostname (Kubernetes sets hostname to pod name)
            pod_name = os.environ.get('HOSTNAME')
            if not pod_name:
                raise RuntimeError("Could not determine pod name from HOSTNAME environment variable")

            logger.info(f"Current pod: {namespace}/{pod_name}")

            # Get the pod instance from Kubernetes API
            v1 = client.CoreV1Api()
            try:
                pod = v1.read_namespaced_pod(name=pod_name, namespace=namespace)
                return pod
            except client.exceptions.ApiException as e:
                logger.error(f"Failed to read pod {namespace}/{pod_name}: {e}")
                raise

        except FileNotFoundError:
            raise RuntimeError("Not running in a Kubernetes pod - namespace file not found")

    def get_cache_volumes(self, pod):
        """Get all cache volumes from the current pod spec and validate configuration"""

        cache_volumes = []

        # Find the container named "setup"
        setup_container = self._find_setup_container(pod)

        # Validate required volumes first
        self._validate_required_volumes(pod, setup_container)

        # Look for volumes with names ending in '-shared-mount' and validate them
        volume_map = {vol.name: vol for vol in pod.spec.volumes}

        for mount in setup_container.volume_mounts:
            if mount.name.endswith('-shared-mount'):
                cache_name = mount.name[:-len('-shared-mount')]

                # Validate that this is an emptyDir volume
                if mount.name not in volume_map:
                    raise ValueError(f"Cache volume '{mount.name}' is mounted but not defined in pod volumes")

                volume = volume_map[mount.name]
                if not volume.empty_dir:
                    raise ValueError(f"Cache volume '{mount.name}' must be an emptyDir volume, but it is not")

                # Validate mount propagation for this volume
                self._validate_cache_volume_mount(setup_container, mount.name, cache_name)

                cache_volumes.append(cache_name)
                logger.info(f"Found and validated cache volume: {cache_name}")

        return cache_volumes

    def _find_setup_container(self, pod):
        """Find the container named 'setup' in the pod spec"""
        # First check init containers
        if pod.spec.init_containers:
            for container in pod.spec.init_containers:
                if container.name == "setup":
                    logger.info(f"Found setup container in init containers: {container.name}")
                    return container

        # If not found in init containers, check regular containers
        if pod.spec.containers:
            for container in pod.spec.containers:
                if container.name == "setup":
                    logger.info(f"Found setup container in regular containers: {container.name}")
                    return container

        # If no container named "setup" is found, raise an error
        raise ValueError("No container named 'setup' found in pod spec. The init container script expects to run in a container named 'setup'.")

    def _validate_required_volumes(self, pod, setup_container):
        """Validate that all required volumes are present and correctly configured"""
        required_volumes = {
            'shared-status': {'type': 'emptyDir', 'mount_path': '/shared-status'},
            'overlay-data': {'type': 'emptyDir', 'mount_path': '/overlay-data'},
            'host-cache': {'type': 'hostPath', 'mount_path': '/host-cache'}
        }

        # Check volumes exist and have correct types
        volume_map = {vol.name: vol for vol in pod.spec.volumes}

        for vol_name, requirements in required_volumes.items():
            if vol_name not in volume_map:
                raise ValueError(f"Required volume '{vol_name}' not found in pod spec")

            volume = volume_map[vol_name]

            if requirements['type'] == 'emptyDir':
                if not volume.empty_dir:
                    raise ValueError(f"Volume '{vol_name}' must be an emptyDir volume")
            elif requirements['type'] == 'hostPath':
                if not volume.host_path:
                    raise ValueError(f"Volume '{vol_name}' must be a hostPath volume")
                if volume.host_path.type != 'DirectoryOrCreate':
                    raise ValueError(f"Volume '{vol_name}' must be a hostPath volume with type 'DirectoryOrCreate', "
                                   f"but found type '{volume.host_path.type}'")

        # Check that volumes are mounted correctly in the setup container
        if not setup_container.volume_mounts:
            raise ValueError("Setup container has no volume mounts")

        mount_map = {mount.name: mount for mount in setup_container.volume_mounts}

        for vol_name, requirements in required_volumes.items():
            if vol_name not in mount_map:
                raise ValueError(f"Required volume '{vol_name}' is not mounted in setup container")

            mount = mount_map[vol_name]
            expected_path = requirements['mount_path']

            if mount.mount_path != expected_path:
                raise ValueError(f"Volume '{vol_name}' must be mounted at '{expected_path}', "
                               f"but found mount path '{mount.mount_path}'")

        logger.info("All required volumes validated successfully")

    def _validate_cache_volume_mount(self, setup_container, volume_name, cache_name):
        """Validate that a cache volume has proper Bidirectional mount propagation"""
        if not setup_container.volume_mounts:
            raise ValueError(f"Cannot validate mount for cache volume '{volume_name}' - setup container has no volume mounts")

        # Find the mount for this volume
        cache_mount = None
        for mount in setup_container.volume_mounts:
            if mount.name == volume_name:
                cache_mount = mount
                break

        if not cache_mount:
            raise ValueError(f"Cache volume '{volume_name}' is not mounted in setup container")

        # Validate mount propagation
        if cache_mount.mount_propagation != 'Bidirectional':
            raise ValueError(f"Cache volume '{volume_name}' must have Bidirectional mount propagation, "
                           f"but found '{cache_mount.mount_propagation}'")

        # Validate mount path follows expected pattern
        expected_path = f"/overlay-data/{cache_name}/mnt"
        if cache_mount.mount_path != expected_path:
            raise ValueError(f"Cache volume '{volume_name}' should be mounted at '{expected_path}', "
                           f"but found mount path '{cache_mount.mount_path}'")

        logger.info(f"Cache volume '{volume_name}' mount configuration validated successfully")

    def create_directory_with_ownership(self, path, uid=1000, gid=1000):
        """Create directory and set ownership to uid:gid"""
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        os.chown(path, uid, gid)
        logger.info(f"Created directory {path} with ownership {uid}:{gid}")

    def run_command(self, cmd, check=True):
        """Run a shell command and log the result"""
        logger.info(f"Running command: {' '.join(cmd)}")
        try:
            result = subprocess.run(cmd, check=check, capture_output=True, text=True)
            if result.stdout:
                logger.info(f"Command output: {result.stdout.strip()}")
            return result
        except subprocess.CalledProcessError as e:
            logger.error(f"Command failed: {e}")
            if e.stdout:
                logger.error(f"stdout: {e.stdout}")
            if e.stderr:
                logger.error(f"stderr: {e.stderr}")
            raise

    def create_overlay_mount(self, cache_name):
        """Create overlay mount for a specific cache"""
        logger.info(f"Creating overlay mount for cache: {cache_name}")

        # Paths for this cache
        host_cache_dir = self.host_cache_path / cache_name
        overlay_cache_dir = self.overlay_data_path / cache_name
        upper_dir = overlay_cache_dir / "upper"
        work_dir = overlay_cache_dir / "work"
        mount_point = overlay_cache_dir / "mnt"

        # 1. Create host cache directory if it doesn't exist
        if not host_cache_dir.exists():
            self.create_directory_with_ownership(host_cache_dir)

        # 2. Create overlay working directories
        self.create_directory_with_ownership(upper_dir)
        self.create_directory_with_ownership(work_dir)

        # 3. Ensure mount point exists (should be created by volume mount)
        mount_point.mkdir(parents=True, exist_ok=True)

        # 4. Create overlay mount
        mount_cmd = [
            "mount", "-t", "overlay", "overlay",
            "-o", f"lowerdir={host_cache_dir},upperdir={upper_dir},workdir={work_dir}",
            str(mount_point)
        ]

        self.run_command(mount_cmd)
        logger.info(f"Successfully created overlay mount for {cache_name}")

    def unmount_overlay(self, cache_name):
        """Unmount overlay for a specific cache"""
        logger.info(f"Unmounting overlay for cache: {cache_name}")

        mount_point = self.overlay_data_path / cache_name / "mnt"

        if mount_point.exists():
            umount_cmd = ["umount", str(mount_point)]
            try:
                self.run_command(umount_cmd)
                logger.info(f"Successfully unmounted overlay for {cache_name}")
            except subprocess.CalledProcessError as e:
                logger.warning(f"Failed to unmount {mount_point}: {e}")
                # Try lazy unmount as fallback
                try:
                    self.run_command(["umount", "-l", str(mount_point)])
                    logger.info(f"Successfully lazy unmounted overlay for {cache_name}")
                except subprocess.CalledProcessError:
                    logger.error(f"Failed to unmount {mount_point} even with lazy unmount")
        else:
            logger.warning(f"Mount point {mount_point} does not exist")

    def startup(self):
        """Handle pod startup - create all overlay mounts"""
        logger.info("Starting init container startup process")

        try:
            # Connect to Kubernetes API
            self.connect_to_k8s()

            # Get current pod instance
            pod = self.get_current_pod()

            # Get all cache volumes from pod spec and validate configuration
            try:
                cache_volumes = self.get_cache_volumes(pod)
            except ValueError as e:
                logger.error(f"Pod configuration validation failed: {e}")
                raise

            if not cache_volumes:
                logger.info("No cache volumes found in pod spec")
            else:
                logger.info(f"Found {len(cache_volumes)} cache volumes to process")

                # Create overlay mounts for each cache
                for cache_name in cache_volumes:
                    try:
                        self.create_overlay_mount(cache_name)
                    except Exception as e:
                        logger.error(f"Failed to create overlay mount for {cache_name}: {e}")
                        raise

            # Signal that setup is complete
            self.shared_status_path.mkdir(parents=True, exist_ok=True)
            self.setup_complete_file.touch()
            logger.info("Created setup_complete file - agent container can now start")

            # Set up signal handler for graceful shutdown
            shutdown_requested = False

            def signal_handler(signum, frame):
                nonlocal shutdown_requested
                logger.info(f"Received signal {signum} - pod shutdown has been initiated")
                shutdown_requested = True

            signal.signal(signal.SIGTERM, signal_handler)

            # Sleep indefinitely to keep init container running
            logger.info("Setup complete. Sleeping indefinitely...")
            logger.info("Waiting for SIGTERM signal to initiate shutdown...")

            while not shutdown_requested:
                try:
                    time.sleep(60)
                except KeyboardInterrupt:
                    logger.info("Received KeyboardInterrupt - pod shutdown has been initiated")
                    break

            logger.info("Exiting startup process - shutdown initiated")

        except Exception as e:
            logger.error(f"Startup failed: {e}")
            sys.exit(1)

    def shutdown(self):
        """Handle pod shutdown - unmount all overlay mounts"""
        logger.info("Starting init container shutdown process")

        try:
            # Find all cache directories under /overlay-data
            if self.overlay_data_path.exists():
                cache_dirs = [d for d in self.overlay_data_path.iterdir()
                             if d.is_dir() and (d / "mnt").exists()]

                if not cache_dirs:
                    logger.info("No cache directories found to unmount")
                else:
                    logger.info(f"Found {len(cache_dirs)} cache directories to unmount")

                    # Unmount each overlay
                    for cache_dir in cache_dirs:
                        cache_name = cache_dir.name
                        try:
                            self.unmount_overlay(cache_name)
                        except Exception as e:
                            logger.error(f"Failed to unmount overlay for {cache_name}: {e}")
                            # Continue with other unmounts even if one fails
            else:
                logger.info("Overlay data directory does not exist")

            logger.info("Shutdown process completed")

        except Exception as e:
            logger.error(f"Shutdown failed: {e}")
            sys.exit(1)

def main():
    if len(sys.argv) != 2:
        print("Usage: python3 init_container.py {startup|shutdown}")
        sys.exit(1)

    command = sys.argv[1]
    manager = InitContainerManager()

    if command == "startup":
        manager.startup()
    elif command == "shutdown":
        manager.shutdown()
    else:
        print(f"Unknown command: {command}")
        print("Usage: python3 init_container.py {startup|shutdown}")
        sys.exit(1)

if __name__ == "__main__":
    main()
