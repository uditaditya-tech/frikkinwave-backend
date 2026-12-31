variable "project" {
  type        = string
  description = "ID of the Google Cloud project."
}

variable "regions" {
  type        = set(string)
  description = "Where a gateway is running."
  default     = ["us"]
}

variable "staging" {
  type        = bool
  description = "Whether staging is running, too. Always in the US."
  default     = false
}

variable "staging_host" {
  type    = string
  default = "api.staging.frikkinwave.com"
}
