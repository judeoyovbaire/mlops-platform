# Secrets Management

Where each credential on the AWS dev platform actually lives, and how to rotate it. `${cluster}` is the cluster name (default `mlops-platform-dev`).

## Overview

Three mechanisms are in use, each for a specific secret:

1. **SSM Parameter Store** (SecureString) for the Grafana admin password.
2. **Secrets Manager + External Secrets Operator** (`ClusterSecretStore aws-sm`) for the optional integrations. Both ExternalSecrets are off by default, so on a default deploy the operator and the store are installed and sync nothing.
3. **IRSA** for AWS API access from pods: no static AWS credentials ([IRSA access matrix](irsa-access-matrix.md)).

The vLLM API key is not managed by the platform: it is a Kubernetes Secret (`mlops/vllm-api-key`) created by hand per session ([`examples/llm-inference/README.md`](../examples/llm-inference/README.md)).

## Secret Types

| Secret | Storage | Consumed by | Source |
|--------|---------|-------------|--------|
| Grafana admin password | SSM SecureString `/${cluster}/grafana/admin-password` | Passed to the chart as the Helm value `grafana.adminPassword`; no ESO | `modules/aws-platform/monitoring.tf` |
| ArgoCD admin login | K8s secret `argocd/argocd-initial-admin-secret` (chart default) | `make port-forward-argocd` prints it | Argo CD chart |
| Slack webhook (optional) | Secrets Manager `${cluster}/alertmanager/slack-webhook-url` | ESO to `monitoring/alertmanager-slack-webhook` when `slack_notifications_enabled` | `environments/aws/dev/secrets.tf`, `modules/aws-platform/external-secrets.tf` |
| Grafana Cloud remote write (optional) | Secrets Manager `${cluster}/grafana-cloud/remote-write` (created by hand) | ESO to `monitoring/grafana-cloud-remote-write` when `enable_grafana_cloud_remote_write` | `modules/aws-platform/monitoring.tf` |
| AWS credentials | IRSA | Pod service accounts | `modules/eks/iam.tf`, `modules/eks/karpenter.tf`, `modules/aws-platform/external-secrets.tf` |

### Retrieval

`make secrets-aws` prints both logins from where each one lives. It reads the ArgoCD entry through a temporary kubeconfig for this cluster, never the current kubectl context. By hand:

```bash
# Grafana
aws ssm get-parameter --name "/${CLUSTER}/grafana/admin-password" --with-decryption --query Parameter.Value --output text
# ArgoCD (user: admin)
kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 --decode
```

## Secret Rotation

### Grafana, ArgoCD

This is a dev cluster that is destroyed after each session, and these passwords are regenerated on every fresh deploy. Rotation is a redeploy.

## Security Best Practices

1. **Never commit secrets** to version control.
2. **Prefer External Secrets Operator** over hand-created Kubernetes secrets.
3. **Implement least privilege**: pods only access secrets they need.
4. **Use IRSA**: avoid static cloud credentials.
