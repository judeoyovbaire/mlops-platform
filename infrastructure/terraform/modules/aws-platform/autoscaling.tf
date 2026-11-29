# KEDA: event-driven autoscaling (JDH-400)
# Feeds a Prometheus query to a HorizontalPodAutoscaler through the external
# metrics API, so the vLLM predictor scales on its own in-flight requests
# rather than on CPU. The ScaledObject is applied with the example
# (examples/llm-inference/autoscaling.yaml).
#
# Teardown: ScaledObjects carry a KEDA finalizer and the chart owns their CRD,
# so scripts/destroy-aws.sh deletes them while the operator still runs.

resource "helm_release" "keda" {
  name             = "keda"
  namespace        = "keda"
  create_namespace = true
  repository       = "https://kedacore.github.io/charts"
  chart            = "keda"
  version          = var.helm_keda_version

  values = [
    file("${path.module}/../../../helm/common/keda-values.yaml")
  ]

  # The chart creates a ServiceMonitor, whose CRD comes with the Prometheus
  # stack.
  depends_on = [helm_release.prometheus_stack]
}
