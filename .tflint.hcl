# TFLint Configuration for MLOps Platform
# https://github.com/terraform-linters/tflint

config {
  # Inspect module calls, remote ones included (what `module = true` meant
  # before TFLint 0.54 removed it). Needs `terraform init` in the directory.
  call_module_type = "all"

  # Force all rules to emit errors
  force = false
}

# Terraform rules
plugin "terraform" {
  enabled = true
  preset  = "recommended"
}

# AWS rules
plugin "aws" {
  enabled = true
  version = "0.50.0"
  source  = "github.com/terraform-linters/tflint-ruleset-aws"
}

# Naming conventions
rule "terraform_naming_convention" {
  enabled = true
  format  = "snake_case"
}

# Require description for variables
rule "terraform_documented_variables" {
  enabled = true
}

# Require description for outputs
rule "terraform_documented_outputs" {
  enabled = true
}

# Warn on deprecated syntax
rule "terraform_deprecated_interpolation" {
  enabled = true
}

# Standard module structure: off. This repository splits a module into one
# file per concern (helm-core.tf, karpenter.tf, ...) with no main.tf, and
# bootstrap/aws is a single file.
rule "terraform_standard_module_structure" {
  enabled = false
}

# Unused declarations
rule "terraform_unused_declarations" {
  enabled = true
}

# Comment syntax
rule "terraform_comment_syntax" {
  enabled = true
}
