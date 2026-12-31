variable "project" {
  type        = string
  description = "ID of the Google Cloud project."
}

variable "size" {
  type        = string
  description = "small: the US with one of everything. full: both regions, with replicas."
  default     = "small"
  validation {
    condition     = contains(["small", "full"], var.size)
    error_message = "The size is small or full."
  }
}

variable "database_tier" {
  type        = string
  description = "Of the replicas. The same as that of the primaries."
  default     = "db-custom-1-3840"
}
