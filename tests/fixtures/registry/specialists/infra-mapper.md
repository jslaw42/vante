+++
name = "infra-mapper"
description = "Maps a domain's or IP's infrastructure"
accepts = ["domain", "ip"]
adapters = ["dns", "subfinder", "crtsh", "rdap"]
+++
Map the subject domains and IPs with dns, subfinder, crtsh and rdap. Report findings with evidence IDs.
