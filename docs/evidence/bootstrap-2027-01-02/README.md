# Bootstrap stack applied, 2027-01-02

Not a session: no cluster existed. The bootstrap stack
(`infrastructure/terraform/bootstrap/aws`), which holds the role GitHub
Actions deploys with, was applied by hand from `main` at `8d807a7`, with the
operator's own credentials.

## What was applied

`plan-and-apply.txt`: 0 added, 4 changed, 2 destroyed.

The live role had not been brought up to `main` since before the classic
loop was removed in December 2026 (pull request #215), so the apply carried
more than the changes of that day:

- **The trust policy.** Subjects are exact matches: runs on `main`, pull
  requests, and jobs that name the `dev` environment. Before, it was a
  pattern match that admitted any environment name.
- **Added permissions:** the login to `public.ecr.aws` for the Karpenter
  chart (#301), use of the session's key for staging weights (#304), and the
  actions for the session copy of the vLLM image (#307).
- **Removed permissions:** the policy for RDS-managed secrets and its
  attachment, the AWS Backup actions, and the load balancer controller's
  policy among those the role may manage. Nothing on `main` uses them.

## What was read back

`read-back.txt`, read-only calls after the apply:

- The role's trust condition: one `StringEquals` block with the audience
  and the three subjects.
- Five policies attached; the RDS one is gone.
- IAM's policy simulation for the role: create, push, describe and delete
  are allowed on `mlops-platform-dev/vllm/vllm-openai`; a push to another
  repository of the same registry is not; the two registry logins are.
- A second `terraform plan`: no changes.

## What this does not show

- The simulation evaluates the role's policies. It is not a call made with
  the role.
- Nothing had assumed the role between the apply and these readings. The
  first uses are the plan job of the next pull request (the `pull_request`
  subject, and the login to `public.ecr.aws`) and the next deploy (the `dev`
  environment).
- That a deploy needs none of the removed permissions is read from the
  Terraform on `main`, not from a deploy.

## Addition, the same day: the first job to use the role

`plan-job-after-apply.txt`: the plan job of the pull request that added this
record. It ran on a `pull_request` event, so it assumed the role through
that subject of the new trust policy, and its login to `public.ecr.aws`
answered "Login Succeeded", where the same step on pull request 301 had
been refused before the apply. Its plan then ran to the end.

That covers two of the things listed above as not shown: the
`pull_request` subject and the registry login, in the plan job. The `dev`
environment subject, the deploy job's login, and everything a deploy does
with the role are still not shown.

## How the captures were made

The plan was written to a file and that file was applied. The captures keep
the plan's resource headers and summary, the apply's completion lines, and
the read-back commands with their output. The account id is replaced by
`<account>`.
