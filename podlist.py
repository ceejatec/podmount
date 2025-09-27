#!/usr/bin/env -S uv run --script

# /// script
# dependencies = [
#   "kubernetes"
# ]
# ///
from kubernetes import client, config
import pprint

def connect():
    # Load kubeconfig from default location or in-cluster config
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()

def read_namespace():
    # Read the current namespace from the service account file
    try:
        with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace", "r") as f:
            namespace = f.read().strip()
            print(f"Current namespace: {namespace}")
            return namespace
    except FileNotFoundError:
        print("Namespace file not found. Are you running inside a pod?")
        return None

def get_self(namespace):

    # Call the TokenReview API to validate the token
    auth_api = client.AuthenticationV1Api()
    body = client.V1SelfSubjectRulesReview(
        spec=client.V1SelfSubjectRulesReviewSpec(namespace=namespace)
    )

    try:
        review = auth_api.create_self_subject_review(body)
        print("Token is valid. User info:")
        pprint.pprint(review.status)
        return review.status
    except client.exceptions.ApiException as e:
        print(f"Failed to identify self: {e}")
        return None

def list_pods(namespace):
    # Create Kubernetes API client
    v1 = client.CoreV1Api()

    # List all pods in the default namespace
    pods = v1.list_namespaced_pod(namespace=namespace)

    print(f"Found {len(pods.items)} pods:")
    for pod in pods.items:
        print(f"  {pod.metadata.namespace}/{pod.metadata.name} - {pod.status.phase}")

    # Retrieve mount points for each container in pod
    for pod in pods.items:
        print(f"\nPod: {pod.metadata.namespace}/{pod.metadata.name} ({len(pod.spec.containers)} containers)")
        for container in pod.spec.containers:
            print(f"  Container: {container.name}")
            print(f"  Image: {container.image}")
            print(f"  Mounts: {len(container.volume_mounts) if container.volume_mounts else 0}")
            for mount in container.volume_mounts:
                if mount.mount_propagation == "Bidirectional":
                    pprint.pprint(mount.to_dict())
            print("end container\n")

if __name__ == "__main__":
    connect()
    ns = read_namespace()
    me = get_self(ns)
    print(f"My pod: {me.user_info.extra['authentication.kubernetes.io/pod-name']}")
    list_pods(ns)
