# Private route verification

CloudDrive uses Tailscale Serve on TCP 9445. The production edge requires PROXY protocol and trusts the existing Tailscale sidecar as its only transport peer. The live Nginx configuration matched the repository. Docker published no port for the CloudDrive application or proxy, the host had no TCP listener on 9445, and Tailscale reported Funnel disabled for that port. [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) · [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel) · [Docker bridge port publishing](https://docs.docker.com/engine/network/port-publishing/)

| Source | Target | Observed result |
| --- | --- | --- |
| NAS host, bound to its active LAN IPv4 address | The NAS LAN address on TCP 9445 | TCP connection refused |
| Existing CloudDrive staging container on disjoint Docker networks | The NAS LAN address on TCP 9445 | TCP connection timed out |
| The same staging container | The production proxy on both bridges and production Apache on its frontend bridge | All TCP connections timed out |
| Existing NAS Tailscale peer | Production status and sign-in | HTTP 200, TLS 1.3 with verified hostname and CA, and HSTS |
| Existing NAS Tailscale peer, anonymous | Files and WebDAV | Files redirected to the same private sign-in URL with HTTP 303, and WebDAV returned HTTP 401 |

Run `tests/private_route_readonly.py` on the NAS and pass the saved public `CloudDrive-CA.crt`. The script uses the running staging container as an unprivileged worker and an anonymous stream through the existing Tailscale peer for comparison. It uses a local socket pair and needs no additional network listener, container, device enrollment, or credentials. `--artifacts` retains a private JSON result.

The negative checks cover the NAS's active IPv4 interface and the independent Docker network namespace. A physical LAN client, WAN ingress, and access from a different enrolled device remain separate checks. A live share or authenticated file read would require an approved synthetic fixture. No such fixture was active for this check.
