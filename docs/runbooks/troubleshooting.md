# Troubleshooting Guide

Common issues and their solutions for the MLOps platform.

> **NetworkPolicies are enforced unless the deploy turned that off.** The VPC CNI network policy agent is set by `enable_network_policy` (`modules/eks`; the deploy workflow's `network_policy` input), on by default since January 2027. Check `kubectl get ds aws-node -n kube-system -o yaml | grep -i network-policy` before chasing "network policy blocking" symptoms; the steps below apply only when it is on. With it on, a debug pod in `default` cannot reach the predictors in `mlops` (only `mlops`, `monitoring` and `kube-system` may), and a pod in `mlops` without a `mlops.io/weights-source` label gets DNS and nothing else.
>
> **Ad-hoc test pods:** in `mlops` and `kserve`, Kyverno enforces resource limits and rejects `:latest` tags and images outside the publisher allow-list (`restrict-image-registries`). Run throwaway debug pods in `default` (no Kyverno scope) with a pinned tag, as below.

## Table of Contents

- [Deployment Issues](#deployment-issues)
- [Inference Service Issues](#inference-service-issues)
- [Networking Issues](#networking-issues)
- [Security Issues](#security-issues)
- [Resource Issues](#resource-issues)

---

## Deployment Issues

### Terraform Apply Fails

**Symptom**: `terraform apply` fails with provider errors

**Diagnosis**:
```bash
# Check provider versions
terraform providers

# Verify credentials
aws sts get-caller-identity
```

**Solutions**:

1. **Lock file mismatch**
   ```bash
   rm .terraform.lock.hcl
   terraform init -upgrade
   ```

2. **State lock stuck**
   ```bash
   # Preferred: releases the S3 lock file
   terraform force-unlock <lock-id>

   # By hand, if force-unlock cannot reach the backend
   aws s3 rm s3://mlops-platform-tfstate-<ACCOUNT_ID>/mlops-platform/dev/terraform.tfstate.tflock
   ```

3. **Resource already exists**
   ```bash
   # Import existing resource
   terraform import <resource_address> <resource_id>
   ```

### Helm Release Fails

**Symptom**: Helm release stuck in `pending-install` or `failed`

**Diagnosis**:
```bash
helm list -A
helm history <release-name> -n <namespace>
```

**Solutions**:

1. **Delete failed release**
   ```bash
   helm uninstall <release-name> -n <namespace>
   # Then re-apply via Terraform
   ```

2. **CRDs not installed**

   KServe CRDs come from the `kserve-crd` Helm release (`modules/aws-platform/helm-core.tf`). Re-run `terraform apply` rather than applying CRDs by hand.

3. **Webhook timeout**
   ```bash
   # Delete blocking webhooks temporarily
   kubectl delete validatingwebhookconfiguration <webhook-name>
   ```

---

## Inference Service Issues

### InferenceService Stuck in "Unknown"

**Symptom**: InferenceService shows `READY: Unknown`

**Diagnosis**:
```bash
kubectl get inferenceservice <name> -n mlops -o yaml
kubectl describe inferenceservice <name> -n mlops
kubectl get pods -n mlops -l serving.kserve.io/inferenceservice=<name>
```

**Solutions**:

1. **Check KServe controller**
   ```bash
   kubectl logs -n kserve -l control-plane=kserve-controller-manager --tail=100
   ```

2. **Rejected at admission**

   The InferenceService or its pod was denied by Kyverno. The KServe controller log or `kubectl describe` names the policy. The usual causes: a missing `mlops.io/*` label, a missing or non-SHA `mlops.io/hf-revision` annotation, a container without CPU and memory limits, or an image outside the registry allow-list.

3. **Image pull error**
   ```bash
   kubectl describe pod -n mlops -l serving.kserve.io/inferenceservice=<name>
   # Check Events section for ImagePullBackOff
   ```

4. **Pod Pending**

   A vLLM pod needs a GPU node. See [GPU Not Available](#gpu-not-available) and the [Karpenter runbook](karpenter-node-not-provisioning.md).

### Model Loading Fails

**Symptom**: The pod starts but vLLM does not become Ready

vLLM downloads the weights from the Hugging Face Hub at start and then loads them; on a cold node that takes several minutes, and the startup probe allows 15.

**Diagnosis**:
```bash
kubectl logs -n mlops <pod-name> -c kserve-container
kubectl logs -n mlops <pod-name> -c route-allowlist
```

**Solutions**:

1. **Missing API key Secret**

   The container reads `mlops/vllm-api-key` (key `api-key`). Create it as described in `examples/llm-inference/README.md`.

2. **CUDA or driver mismatch**

   The default image needs NVIDIA driver 580 or newer, which the pinned node AMI ships. The `-cu129` image tags are the fallback (see the header of `examples/llm-inference/kserve-vllm.yaml`).

3. **Out of GPU memory**

   Lower `--max-model-len` or `--gpu-memory-utilization`, or use a smaller or quantized model. Each configuration in the example is sized for one A10G (24 GB).

4. **Download fails**

   The pod needs HTTPS egress to the Hub through the NAT gateway. Check the revision in `--revision` exists for that model.

### High Latency

**Symptom**: Time to first token grows

**Diagnosis**:
```bash
kubectl port-forward -n monitoring svc/prometheus-kube-prometheus-prometheus 9090:9090
# TTFT p95:
#   histogram_quantile(0.95, sum by (le, inference_service) (rate(vllm:time_to_first_token_seconds_bucket[5m])))
# Requests waiting for a slot:
#   sum by (inference_service) (vllm:num_requests_waiting)
```

The "LLM Serving on GPU" board in Grafana shows the same series.

**Solutions**:

1. **Requests are queueing** (`vllm:num_requests_waiting` above 0)

   The replica is saturated. Lower the client concurrency, or add a replica. `examples/llm-inference/autoscaling.yaml` scales `llm-qwen-1p5b` to two replicas with KEDA. On 2026-12-23 the second replica served 6 min 18 s after the scale-out decision, so it relieves sustained load, not a short burst. The GPU pool allows two nodes.

2. **Long prompts**

   Time to first token grows with prompt length. Compare against the measured sweep in `examples/llm-inference/results/`.

---

## Networking Issues

There are no Ingress objects; UIs and services are reached with `kubectl port-forward` (see the `port-forward-*` Makefile targets).

### Pods Cannot Reach External Services

**Symptom**: Pods timeout when calling external APIs

**Diagnosis**:
```bash
kubectl run test-net -n default --rm -it --image=busybox:1.36 -- wget -O- https://google.com
```

**Solutions**:

1. **Network policy blocking egress** (not in a deploy with enforcement turned off)
   ```bash
   kubectl get networkpolicy -n <namespace>
   # Check egress rules
   ```

2. **NAT Gateway issue (AWS)**
   ```bash
   # Check NAT gateway in VPC console
   aws ec2 describe-nat-gateways
   ```

3. **DNS not working**
   ```bash
   kubectl run test-dns -n default --rm -it --image=busybox:1.36 -- nslookup google.com
   ```

---

## Security Issues

### Pod Rejected by PSA

**Symptom**: Pod fails to create with security context error

**Diagnosis**:
```bash
kubectl describe pod <pod-name> -n <namespace>
# Look for: "violates PodSecurity"
```

**Solutions**:

1. **Add required security context**
   ```yaml
   securityContext:
     runAsNonRoot: true
     runAsUser: 1000
     seccompProfile:
       type: RuntimeDefault
   containers:
     - securityContext:
         allowPrivilegeEscalation: false
         capabilities:
           drop: ["ALL"]
   ```

2. **Change namespace PSA level** (if appropriate)
   ```bash
   kubectl label namespace <ns> pod-security.kubernetes.io/enforce=baseline --overwrite
   ```

### Kyverno Policy Blocking Resources

**Symptom**: Resources rejected by Kyverno admission webhook

**Diagnosis**:
```bash
kubectl get policyreport -A
kubectl describe clusterpolicy <policy-name>
```

**Solutions**:

1. **Check policy details**
   ```bash
   kubectl get clusterpolicy <name> -o yaml
   ```

2. **Create policy exception**
   ```yaml
   apiVersion: kyverno.io/v2
   kind: PolicyException
   metadata:
     name: allow-specific-resource
   spec:
     exceptions:
     - policyName: require-resource-limits
       ruleNames:
       - validate-resources
     match:
       any:
       - resources:
           kinds:
           - Pod
           namespaces:
           - special-namespace
   ```

---

## Resource Issues

### Pods OOMKilled

**Symptom**: Pod restarts with `OOMKilled` reason

**Diagnosis**:
```bash
kubectl describe pod <pod-name> -n <namespace> | grep -A5 "Last State"
kubectl top pods -n <namespace>
```

**Solutions**:

1. **Increase memory limit**
   ```yaml
   resources:
     limits:
       memory: 4Gi  # Increase
   ```

2. **Check for memory leaks**
   ```bash
   # Monitor memory over time
   kubectl top pod <pod-name> -n <namespace> --containers
   ```

### GPU Not Available

**Symptom**: GPU pods stuck in Pending

**Diagnosis**:
```bash
kubectl describe pod <pod-name> -n <namespace>
# Look for: "Insufficient nvidia.com/gpu"

kubectl get nodes -l node-type=gpu
```

**Solutions**:

1. **No GPU nodes**
   ```bash
   # AWS Karpenter - check nodepools
   kubectl get nodepools
   kubectl describe nodepool gpu-workloads
   ```

2. **GPU driver not installed**
   ```bash
   # Check nvidia device plugin (Helm release in kube-system, aws-platform/gpu.tf)
   kubectl get ds -n kube-system -l app.kubernetes.io/name=nvidia-device-plugin
   ```

3. **Missing tolerations**
   ```yaml
   tolerations:
     - key: nvidia.com/gpu
       operator: Exists
       effect: NoSchedule
   ```

### Disk Pressure

**Symptom**: Node shows DiskPressure condition

**Diagnosis**:
```bash
kubectl describe node <node-name> | grep -A10 Conditions
```

**Solutions**:

1. **Clean up unused images**
   ```bash
   # Done automatically by kubelet, but can force
   kubectl get pods -A -o wide | grep <node-name>
   # Identify unused images
   ```

2. **Increase node disk size** (via Terraform)

   Karpenter nodes get their root volume from the EC2NodeClass `volumeSize` in `modules/aws-platform/karpenter.tf`: `100Gi` for `gpu`, `50Gi` for `default`.

3. **Clean up completed pods**
   ```bash
   kubectl delete pods --field-selector=status.phase==Succeeded -A
   kubectl delete pods --field-selector=status.phase==Failed -A
   ```
