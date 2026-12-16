# Native DNS lookups use DNS over HTTPS

The native DNS adapter sends RFC 8484 DoH queries through vante's own HTTP client instead of plain UDP DNS. Every native adapter has to honour the configured egress, and UDP DNS can't pass through an HTTP proxy or Tor, nor through a SOCKS proxy unless both it and the client support SOCKS5 UDP relay, so it would usually go around the analyst's proxy without any sign and leak which names an investigation looks up. The resolver also sees every name queried, so the default is Quad9, a non-profit under Swiss jurisdiction that doesn't log client IPs. The resolver is configurable, and the one used is recorded in each adapter run's evidence. Queries go over HTTP/2, the minimum RFC 8484 recommends; Quad9 refuses HTTP/1.1.

## Considered Options

- The system resolver or UDP DNS through `dnspython`: bypasses egress.
- Cloudflare or Google as the default resolver: both work, but Quad9's logging policy suits OSINT better.
