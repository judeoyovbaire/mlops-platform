# Kyverno - Kubernetes Native Policy Engine
# Kyverno provides policy-as-code for Kubernetes using YAML (no Rego required)
# CNCF Incubating project - simpler alternative to OPA/Gatekeeper
# Reference: https://kyverno.io/

# Kyverno namespace with PSA
resource "kubernetes_namespace_v1" "kyverno" {
  metadata {
    name = "kyverno"
    labels = {
      "app.kubernetes.io/name"    = "kyverno"
      "app.kubernetes.io/part-of" = "mlops-platform"
      # Kyverno controllers need elevated permissions
      "pod-security.kubernetes.io/enforce"         = "privileged"
      "pod-security.kubernetes.io/enforce-version" = "latest"
    }
  }
}

# Kyverno Helm release
resource "helm_release" "kyverno" {
  name       = "kyverno"
  repository = "https://kyverno.github.io/kyverno"
  chart      = "kyverno"
  version    = var.helm_kyverno_version
  namespace  = kubernetes_namespace_v1.kyverno.metadata[0].name

  # Increase timeout for CRD installation
  timeout = 600

  set = [
    # Admission controller configuration
    {
      name  = "admissionController.replicas"
      value = "2"
    },
    # Background controller for report generation
    {
      name  = "backgroundController.replicas"
      value = "1"
    },
    # Reports controller
    {
      name  = "reportsController.replicas"
      value = "1"
    },
    # Cleanup controller
    {
      name  = "cleanupController.replicas"
      value = "1"
    },
    # Resource limits for admission controller
    {
      name  = "admissionController.container.resources.requests.cpu"
      value = "100m"
    },
    {
      name  = "admissionController.container.resources.requests.memory"
      value = "256Mi"
    },
    {
      name  = "admissionController.container.resources.limits.cpu"
      value = "500m"
    },
    {
      name  = "admissionController.container.resources.limits.memory"
      value = "512Mi"
    },
    # ServiceMonitors for the controllers that emit kyverno_policy_results_total
    # (admission requests and background scans) and the reports controller;
    # the cleanup controller emits none of the policy metrics and is left out.
    # Without them Prometheus had no Kyverno target and KyvernoPolicyViolations
    # evaluated on no data (session 2, 2026-11-21, JDH-417). Prometheus
    # selects every ServiceMonitor (serviceMonitorSelectorNilUsesHelmValues
    # is false), so no release label is needed.
    {
      name  = "admissionController.serviceMonitor.enabled"
      value = "true"
    },
    {
      name  = "backgroundController.serviceMonitor.enabled"
      value = "true"
    },
    {
      name  = "reportsController.serviceMonitor.enabled"
      value = "true"
    },
  ]

  # The chart creates ServiceMonitors (enabled above), whose CRD comes with
  # the Prometheus stack. Until December 2026 both releases happened to start
  # together, behind the wait on the load balancer controller.
  depends_on = [
    kubernetes_namespace_v1.kyverno,
    helm_release.prometheus_stack
  ]
}

# Kyverno Cluster Policies - MLOps Best Practices

# The four pod rules below (limits, latest tag, registries, privileged) cover
# init containers as well as containers, and the image and privileged rules
# cover ephemeral containers too (JDH-401): until then an init container
# bypassed all four. tests/policies/pod-rules runs them with the Kyverno CLI.

# Policy: Require resource limits on containers and init containers
resource "kubectl_manifest" "kyverno_require_limits" {
  yaml_body = <<-YAML
    apiVersion: kyverno.io/v1
    kind: ClusterPolicy
    metadata:
      name: require-resource-limits
      annotations:
        policies.kyverno.io/title: Require Resource Limits
        policies.kyverno.io/category: Best Practices
        policies.kyverno.io/severity: medium
        policies.kyverno.io/description: >-
          Pods must specify resource limits to prevent resource exhaustion.
          Critical for ML workloads that can consume unbounded resources.
    spec:
      validationFailureAction: Enforce
      background: true
      rules:
        - name: validate-resources
          match:
            any:
              - resources:
                  kinds:
                    - Pod
                  namespaces:
                    - mlops
                    - kserve
          validate:
            message: "CPU and memory limits are required for containers and init containers in ML namespaces."
            pattern:
              spec:
                # =(key): checked when present. Ephemeral containers are left
                # out: the API does not let them carry resources.
                =(initContainers):
                  - resources:
                      limits:
                        memory: "?*"
                        cpu: "?*"
                containers:
                  - resources:
                      limits:
                        memory: "?*"
                        cpu: "?*"
  YAML

  depends_on = [helm_release.kyverno]
}

# Policy: Disallow latest tag for container images
resource "kubectl_manifest" "kyverno_disallow_latest_tag" {
  yaml_body = <<-YAML
    apiVersion: kyverno.io/v1
    kind: ClusterPolicy
    metadata:
      name: disallow-latest-tag
      annotations:
        policies.kyverno.io/title: Disallow Latest Tag
        policies.kyverno.io/category: Best Practices
        policies.kyverno.io/severity: medium
        policies.kyverno.io/description: >-
          Container images must use explicit version tags, not 'latest'
          and not an image name with neither a tag nor a digest.
          Ensures reproducibility of ML model deployments.
    spec:
      validationFailureAction: Enforce
      background: true
      rules:
        - name: validate-image-tag
          match:
            any:
              - resources:
                  kinds:
                    - Pod
                  namespaces:
                    - mlops
                    - kserve
          validate:
            message: "Using 'latest' tag is not allowed. Specify a version tag for reproducibility."
            pattern:
              spec:
                =(ephemeralContainers):
                  - image: "!*:latest"
                =(initContainers):
                  - image: "!*:latest"
                containers:
                  - image: "!*:latest"
        # An image with no tag is pulled as :latest, and "!*:latest" does not
        # see it. A digest (name@sha256:...) has a colon and passes. A
        # registry port (host:5000/name) also has one, so an untagged image
        # behind a port still slips through.
        - name: require-image-tag
          match:
            any:
              - resources:
                  kinds:
                    - Pod
                  namespaces:
                    - mlops
                    - kserve
          validate:
            message: "An image tag or digest is required: an image without one is pulled as 'latest'."
            pattern:
              spec:
                =(ephemeralContainers):
                  - image: "*:*"
                =(initContainers):
                  - image: "*:*"
                containers:
                  - image: "*:*"
  YAML

  depends_on = [helm_release.kyverno]
}

# Policy: Require labels on pods for MLOps traceability
resource "kubectl_manifest" "kyverno_require_labels" {
  yaml_body = <<-YAML
    apiVersion: kyverno.io/v1
    kind: ClusterPolicy
    metadata:
      name: require-mlops-labels
      annotations:
        policies.kyverno.io/title: Require MLOps Labels
        policies.kyverno.io/category: Best Practices
        policies.kyverno.io/severity: low
        policies.kyverno.io/description: >-
          Pods in ML namespaces should have labels for tracking model versions,
          experiment IDs, and ownership.
    spec:
      validationFailureAction: Audit
      background: true
      rules:
        - name: check-labels
          match:
            any:
              - resources:
                  kinds:
                    - Pod
                  namespaces:
                    - mlops
          validate:
            message: "Pods should have 'app.kubernetes.io/name' label for identification."
            pattern:
              metadata:
                labels:
                  app.kubernetes.io/name: "?*"
  YAML

  depends_on = [helm_release.kyverno]
}

# The session copy of the vLLM image (modules/eks storage.tf, ADR-023).
#
# Two entries for one exact repository, not a registry wildcard: the full
# repository URL (account, region and path) followed by ":" for a tag, and
# by "@sha256:" for a digest. Both start with a literal and the only "*" is
# the last character, so they match that repository by tag, by digest, or by
# tag and digest. They do not match another repository of the same registry,
# one whose name only begins with this one (the next character would have to
# be ":" or "@"), the same path in another account or region, or a registry
# whose path contains the URL. A pattern match is not a parse: the "*" also
# takes "/" and ":", which a tag cannot contain, so such a string is not an
# image the entry could be made to pull from elsewhere.
# tests/policies/session-registry holds these cases.
#
# The three image lists of restrict-image-registries below end with this
# local. It is empty unless the repository exists (off by default, not yet
# run), and then the policy Terraform applies is what it was before this
# local, character for character: the comments inside that heredoc and its
# message are left as they were for that reason, and still say that no
# workload pulls from ECR and name no ECR repository. With the repository on,
# that stops being the whole truth; this comment is where it is said.
locals {
  # Empty unless the session repository exists (modules/eks, off by default).
  session_registry_entry = try(var.eks.session_image_repository_url, null) == null ? "" : " | ${var.eks.session_image_repository_url}:* | ${var.eks.session_image_repository_url}@sha256:*"
}

# Policy: Restrict image registries to trusted sources
resource "kubectl_manifest" "kyverno_restrict_registries" {
  yaml_body = <<-YAML
    apiVersion: kyverno.io/v1
    kind: ClusterPolicy
    metadata:
      name: restrict-image-registries
      annotations:
        policies.kyverno.io/title: Restrict Image Registries
        policies.kyverno.io/category: Security
        policies.kyverno.io/severity: high
        policies.kyverno.io/description: >-
          Only allow container images from the publishers this platform uses.
          Prevents supply chain attacks in ML pipelines.
    spec:
      validationFailureAction: Enforce
      background: true
      rules:
        - name: validate-registries
          match:
            any:
              - resources:
                  kinds:
                    - Pod
                  namespaces:
                    - mlops
                    - kserve
          validate:
            message: "Images must come from this repository on ghcr.io, quay.io/nginx, quay.io/brancz, or the kserve and vllm organisations on docker.io."
            pattern:
              spec:
                # The same list three times: init and ephemeral containers
                # (kubectl debug) are held to it as well. A test keeps the
                # three equal. Every entry starts with a literal registry or
                # Docker Hub organisation: "*" also matches "/" and ":", so an
                # entry that began with it (the former "*.amazonaws.com/*")
                # admitted any registry whose path contained the rest. No
                # workload here pulls from ECR since the repository was
                # removed; the EKS add-ons that do run in kube-system.
                # The list names publishers, not registries: "ghcr.io/*"
                # admitted anyone's image on ghcr.io. In use: this
                # repository's images, the nginx sidecar (quay.io/nginx), the
                # KServe controller (kserve) with its kube-rbac-proxy
                # (quay.io/brancz), and vLLM. The containers KServe can
                # inject (storage-initializer, agent, router) are kserve/*
                # too. A chart that moves an image to another publisher is
                # denied at deploy until the list follows; Renovate does not
                # automerge the KServe chart for that reason.
                =(ephemeralContainers):
                  - image: "ghcr.io/judeoyovbaire/mlops-platform/* | quay.io/nginx/* | quay.io/brancz/* | docker.io/kserve/* | kserve/* | docker.io/vllm/* | vllm/*${local.session_registry_entry}"
                =(initContainers):
                  - image: "ghcr.io/judeoyovbaire/mlops-platform/* | quay.io/nginx/* | quay.io/brancz/* | docker.io/kserve/* | kserve/* | docker.io/vllm/* | vllm/*${local.session_registry_entry}"
                containers:
                  - image: "ghcr.io/judeoyovbaire/mlops-platform/* | quay.io/nginx/* | quay.io/brancz/* | docker.io/kserve/* | kserve/* | docker.io/vllm/* | vllm/*${local.session_registry_entry}"
  YAML

  depends_on = [helm_release.kyverno]
}

# Policy: Disallow privileged containers
resource "kubectl_manifest" "kyverno_disallow_privileged" {
  yaml_body = <<-YAML
    apiVersion: kyverno.io/v1
    kind: ClusterPolicy
    metadata:
      name: disallow-privileged-containers
      annotations:
        policies.kyverno.io/title: Disallow Privileged Containers
        policies.kyverno.io/category: Pod Security Standards (Baseline)
        policies.kyverno.io/severity: high
        policies.kyverno.io/description: >-
          Privileged containers are not allowed in ML namespaces.
          Enforced in all environments for security.
    spec:
      validationFailureAction: Enforce
      background: true
      rules:
        - name: privileged-containers
          match:
            any:
              - resources:
                  kinds:
                    - Pod
                  namespaces:
                    - mlops
                    - kserve
          validate:
            message: "Privileged mode is not allowed. Set securityContext.privileged to false or omit it."
            pattern:
              spec:
                =(ephemeralContainers):
                  - =(securityContext):
                      =(privileged): "false"
                =(initContainers):
                  - =(securityContext):
                      =(privileged): "false"
                containers:
                  - =(securityContext):
                      =(privileged): "false"
  YAML

  depends_on = [helm_release.kyverno]
}

# add-default-networkpolicy lives in infrastructure/kubernetes/governance/
# (ArgoCD baseline): Kyverno 1.19 admits a generate rule only if the submitter
# can create the generated kind through Kubernetes RBAC, and the CI role is an
# admin through an EKS access policy, which that check does not see (2026-11-01
# dry run: "policy author ... is not authorized").
