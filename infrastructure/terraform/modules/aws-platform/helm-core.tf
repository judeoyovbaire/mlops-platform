# Core Helm Releases

# No AWS Load Balancer Controller: nothing here creates an Ingress, a Service
# of type LoadBalancer or a Gateway, and the UIs are reached by port-forward.
# It was removed in December 2026 with its IAM role, and with it the wait that
# every other release had on its Service webhook.

# cert-manager (required by KServe)
resource "helm_release" "cert_manager" {
  name             = "cert-manager"
  repository       = "https://charts.jetstack.io"
  chart            = "cert-manager"
  version          = var.helm_cert_manager_version
  namespace        = "cert-manager"
  create_namespace = true

  set = [
    # crds.enabled replaces the deprecated installCRDs; set only one.
    # crds.keep defaults to true (CRDs survive helm uninstall).
    {
      name  = "crds.enabled"
      value = "true"
    },
  ]
}

# ArgoCD
resource "helm_release" "argocd" {
  name             = "argocd"
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = var.helm_argocd_version
  namespace        = "argocd"
  create_namespace = true

  values = concat(
    [file("${path.module}/../../../helm/aws/argocd-values.yaml")],
    [for f in var.argocd_extra_values_files : file(f)],
  )
}

# KServe CRDs
resource "helm_release" "kserve" {
  name       = "kserve"
  repository = "oci://ghcr.io/kserve/charts"
  chart      = "kserve-crd"
  version    = var.helm_kserve_version # Note: KServe OCI charts require 'v' prefix
  namespace  = kubernetes_namespace_v1.kserve.metadata[0].name

  depends_on = [helm_release.cert_manager]
}

# KServe Controller. The single `kserve` chart stopped at v0.16.0; from
# v0.17 the controller is `kserve-resources` and the ClusterServingRuntimes
# moved to `kserve-runtime-configs`. That chart is not installed: the vLLM
# InferenceServices (examples/llm-inference) bring their own container under
# spec.predictor.containers and select no runtime.
resource "helm_release" "kserve_controller" {
  name       = "kserve-controller"
  repository = "oci://ghcr.io/kserve/charts"
  chart      = "kserve-resources"
  version    = var.helm_kserve_version # Note: KServe OCI charts require 'v' prefix
  namespace  = kubernetes_namespace_v1.kserve.metadata[0].name

  set = [
    # Standard is KServe's current name for RawDeployment (a deprecated alias it
    # still parses). The kserve-resources default is Knative, so this is required.
    {
      name  = "kserve.controller.deploymentMode"
      value = "Standard"
    },
    # kserve-resources defaults to Always from v0.19; the tag is pinned, so do
    # not re-pull from Docker Hub (anonymous rate limit via NAT) on each restart.
    {
      name  = "kserve.controller.imagePullPolicy"
      value = "IfNotPresent"
    },
    # Disable KServe's built-in ingress creation - no Ingress is created; access via port-forward
    {
      name  = "kserve.controller.gateway.disableIngressCreation"
      value = "true"
    },
    {
      name  = "kserve.controller.gateway.disableIstioVirtualHost"
      value = "true"
    },
    # Left as they were. KServe refuses to start with an empty
    # ingressGateway. className is read only when an Ingress is created, which
    # is disabled above; the class it names went with the load balancer
    # controller.
    {
      name  = "kserve.controller.gateway.ingressGateway.gateway"
      value = "kserve/kserve-ingress-gateway"
    },
    {
      name  = "kserve.controller.gateway.ingressGateway.className"
      value = "alb"
    },
    {
      name  = "kserve.controller.gateway.domain"
      value = var.kserve_ingress_domain
    },
  ]

  depends_on = [helm_release.kserve]
}
