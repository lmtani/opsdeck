"""ShieldProvider implementations, one subpackage per LogSourceKind. Each
finds the surfaces of a source's project, reports their traffic in the
domain's measures, and reads the changes to access and defenses and the
refused requests.

- gcp/  Cloud Monitoring metrics plus the project's Cloud Logging entries
"""
