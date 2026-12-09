#!/bin/bash
# Live admission tests for the Kyverno pod rules (JDH-401 check 8), server-side dry run.
# Nothing is created except the probe pod, which the ephemeral-container tests need.
export KUBECONFIG=${KUBECONFIG:?set KUBECONFIG}
NGINX=quay.io/nginx/nginx-unprivileged:1.31.7-alpine
FETCH=ghcr.io/judeoyovbaire/mlops-platform/weights-fetch:730ba66

pod() { # name, init-container yaml (indented 4), main image
cat <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $1
  namespace: mlops
  labels:
    app.kubernetes.io/name: kyverno-probe
spec:
$2
  containers:
    - name: main
      image: $3
      command: ["sleep", "3600"]
      resources:
        requests: {cpu: 50m, memory: 64Mi}
        limits: {cpu: 100m, memory: 64Mi}
      securityContext:
        allowPrivilegeEscalation: false
        runAsNonRoot: true
        runAsUser: 101
        capabilities: {drop: ["ALL"]}
        seccompProfile: {type: RuntimeDefault}
EOF
}
init() { # image, extra lines
cat <<EOF
  initContainers:
    - name: init
      image: $1
      command: ["true"]
$2
EOF
}
LIMITS='      resources:
        limits: {cpu: 100m, memory: 64Mi}'

try() { # label, expected, manifest
  echo "### $1 (expected: $2)"
  echo "$3" | kubectl apply --dry-run=server -f - 2>&1 | sed 's/^/    /' | cut -c1-600
  echo
}

echo "# Kyverno pod rules on the live cluster, $(date -u +%Y-%m-%dT%H:%MZ), kubectl apply --dry-run=server"
echo "# NetworkPolicy enforcement: off at this point (it does not bear on admission)."
echo
try "good pod, no init container" "admitted" "$(pod probe-good "" $NGINX)"
try "good init container" "admitted" "$(pod probe-good-init "$(init $FETCH "$LIMITS")" $NGINX)"
try "init container from a registry off the list (docker.io/library/busybox:1.37)" "denied by restrict-image-registries" "$(pod probe-bad-registry-init "$(init docker.io/library/busybox:1.37 "$LIMITS")" $NGINX)"
try "init container from another publisher on ghcr.io" "denied by restrict-image-registries" "$(pod probe-other-publisher "$(init ghcr.io/someone-else/anything:1.0 "$LIMITS")" $NGINX)"
try "init container from ECR" "denied by restrict-image-registries" "$(pod probe-ecr "$(init 602401143452.dkr.ecr.eu-west-1.amazonaws.com/eks/pause:3.10 "$LIMITS")" $NGINX)"
try "init container with :latest" "denied by disallow-latest-tag" "$(pod probe-latest-init "$(init quay.io/nginx/nginx-unprivileged:latest "$LIMITS")" $NGINX)"
try "init container with no tag" "denied by disallow-latest-tag / require-image-tag" "$(pod probe-untagged-init "$(init quay.io/nginx/nginx-unprivileged "$LIMITS")" $NGINX)"
try "init container without limits" "denied by require-resource-limits" "$(pod probe-no-limits-init "$(init $FETCH "")" $NGINX)"
try "privileged init container" "denied (Kyverno and Pod Security)" "$(pod probe-privileged-init "$(init $FETCH "$LIMITS
      securityContext:
        privileged: true")" $NGINX)"
try "main container from a dropped organisation (pytorch/pytorch:2.5.1)" "denied by restrict-image-registries" "$(pod probe-dropped-org "" pytorch/pytorch:2.5.1)"

echo "### Deployment whose pod template has an init container off the list (expected: denied by the generated rule)"
cat <<EOF | kubectl apply --dry-run=server -f - 2>&1 | sed 's/^/    /' | cut -c1-600
apiVersion: apps/v1
kind: Deployment
metadata:
  name: probe-deploy
  namespace: mlops
spec:
  replicas: 1
  selector: {matchLabels: {app: probe-deploy}}
  template:
    metadata:
      labels: {app: probe-deploy, app.kubernetes.io/name: kyverno-probe}
    spec:
      initContainers:
        - name: init
          image: docker.io/library/busybox:1.37
          resources: {limits: {cpu: 100m, memory: 64Mi}}
      containers:
        - name: main
          image: $NGINX
          resources: {limits: {cpu: 100m, memory: 64Mi}}
EOF
echo
