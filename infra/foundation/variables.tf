# Neither of these belongs in Git, because the repository is public.
variable "project" {
  type        = string
  description = "ID of the Google Cloud project."
}

variable "billing_account" {
  type        = string
  description = "What the budget watches."
}

variable "api_host" {
  type        = string
  description = "Name of the API."
  default     = "api.frikkinwave.com"
}

variable "staging_host" {
  type    = string
  default = "api.staging.frikkinwave.com"
}

variable "repository" {
  type        = string
  description = "The only GitHub repository that may publish images."
  default     = "uditaditya-tech/frikkinwave-backend"
}

variable "database_tier" {
  type        = string
  description = "1 CPU and 3.75 GB. The first load tests in the cloud correct it."
  default     = "db-custom-1-3840"
}

variable "budget" {
  type        = object({ amount = number, currency = string })
  description = "About $200, in the currency of the billing account."
  default     = { amount = 18000, currency = "INR" }
}
