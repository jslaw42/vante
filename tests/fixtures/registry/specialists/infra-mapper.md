+++
name = "infra-mapper"
description = "Maps a domain's DNS records and subdomains"
accepts = ["domain"]
adapters = ["dns", "subfinder"]
+++
Map the subject domains with dns and subfinder. Report findings with evidence IDs.
