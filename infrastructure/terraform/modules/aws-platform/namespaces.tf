# Kubernetes Namespaces with Pod Security Standards (PSA)
# PSA enforcement levels:
# - restricted: Highly restricted, follows Pod hardening best practices
# - baseline: Minimally restrictive, prevents known privilege escalations
# - privileged: Unrestricted (system namespaces only)
#
# Enforcement strategy:
# - kserve: restricted (KServe controller namespace)
# - mlops: baseline (KServe runtime images don't set seccompProfile)
# - monitoring, kyverno: privileged (system components)

resource "kubernetes_namespace_v1" "mlops" {
  metadata {
    name = "mlops"
    labels = {
      "app.kubernetes.io/name"    = "mlops-platform"
      "app.kubernetes.io/part-of" = "mlops-platform"
      # KServe runtime images don't set seccompProfile, requires baseline
      "pod-security.kubernetes.io/enforce"         = "baseline"
      "pod-security.kubernetes.io/enforce-version" = "latest"
      "pod-security.kubernetes.io/warn"            = "baseline"
      "pod-security.kubernetes.io/warn-version"    = "latest"
      "pod-security.kubernetes.io/audit"           = "restricted"
      "pod-security.kubernetes.io/audit-version"   = "latest"
    }
  }
}

resource "kubernetes_namespace_v1" "kserve" {
  metadata {
    name = "kserve"
    labels = {
      "app.kubernetes.io/name"                     = "mlops-platform"
      "app.kubernetes.io/part-of"                  = "mlops-platform"
      "pod-security.kubernetes.io/enforce"         = "restricted"
      "pod-security.kubernetes.io/enforce-version" = "latest"
      "pod-security.kubernetes.io/warn"            = "restricted"
      "pod-security.kubernetes.io/warn-version"    = "latest"
      "pod-security.kubernetes.io/audit"           = "restricted"
      "pod-security.kubernetes.io/audit-version"   = "latest"
    }
  }
}
