# BGP-MUP (SRv6 MUP)

This feature requires the basic knowledge about how `bgperf2` works.
Please refer to [this guide](https://github.com/netenglabs/bgperf2/blob/master/docs/how_bgperf_works.md).

`bgperf2` supports benchmarking BGP-MUP
([RFC 9833](https://www.rfc-editor.org/rfc/rfc9833.txt), SAFI 85), the
control-plane carrier for SRv6 Mobile User Plane sessions
([RFC 9433](https://www.rfc-editor.org/rfc/rfc9433.txt)). Passing `--mup`
switches both the tester and the target into MUP mode: the tester emits
T1ST or T2ST NLRIs through ExaBGP, the target activates the MUP AF, and
the monitor counts received MUP routes.

For FRR `frr_c`, bgpd runs without zebra (BGP control-plane only), so
MUP routes are processed and re-advertised but not installed into the
Linux FIB. End-to-end dataplane behaviour is covered by
`srv6-mup-tests`.

## Quick start

```shell
$ python3 bgperf2.py update -t frr_c
$ python3 bgperf2.py bench -t frr_c --tester-type exa --mup -n 2 -p 5
```

`update -t frr_c` clones `higebu/frr` branch `seg6-mobile` by default and
builds an FRR container with BGP-MUP support.

## Scope

| Component | Phase 1 support |
|---|---|
| Tester | `--tester-type exa` only (ExaBGP) |
| Target | `frr_c` (FRR `seg6-mobile`), `gobgp`, `rustybgp` |
| Monitor | GoBGP (`ipv4-mup` AF activated automatically) |
| Route type | T1ST (default) or T2ST, injected from the tester |
| AFI | IPv4 only (`ipv4-mup` / `address-family ipv4 mup`) |
| Dataplane | not installed (FRR runs bgpd `-Z`, no zebra) |

ISD/DSD origination on the target, IPv6 MUP, VRF slicing, BIRD/OpenBGP as
MUP target, and MRT replay of MUP NLRIs are not supported in this phase.

## Options

| Flag | Default | Description |
|---|---|---|
| `--mup` | off | Enable BGP-MUP mode |
| `--mup-route-type` | `t1st` | `t1st` or `t2st` |
| `--srv6-locator-name` | `loc1` | Locator name configured under FRR `segment-routing srv6` |
| `--srv6-locator-prefix` | `2001:db8:e::/48` | Locator prefix |
| `--mup-rd-base` | `100:100` | Route Distinguisher carried on each MUP NLRI |
| `--mup-rt-base` | `65001:1` | Route Target extended community |
| `--mup-endpoint-base` | `10.99.0.0` | Base IPv4 endpoint for T1ST/T2ST |
| `--mup-qfi` | `9` | QoS Flow Identifier (T1ST only) |

Per-route TEID and endpoint are auto-derived from the prefix index plus a
per-peer offset so that all `(RD, UE-prefix, TEID, endpoint)` tuples remain
unique across peers.

## Verifying a run

```shell
# Inside the target container
$ vtysh -c 'show bgp ipv4 mup summary json'

# bgpd.log should contain one line per peer
$ grep 'End-of-RIB for IPv4 MUP' /tmp/bgperf2/<bench-name>/frr/bgpd.log
```

The monitor's `gobgp neighbor -j` output reports the accepted count under
the `ipv4-mup` AFI/SAFI entry instead of `ipv4-unicast`.

## Generated configuration (excerpt)

Tester (`ExaBGP`):

```
neighbor <target> {
    ...
    family { ipv4 mup; }
    announce {
        ipv4 {
            mup mup-t1st 100.0.0.0/32 rd 100:100 teid 1 qfi 9
                endpoint 10.99.0.0 source <peer> next-hop <peer>
                extended-community [ target:65001:1 ];
            ...
        }
    }
}
```

Target (`FRR`):

```
router bgp 1000
 ...
 no bgp default ipv4-unicast
 address-family ipv4 mup
  neighbor <peer> activate
  neighbor <peer> soft-reconfiguration inbound
  ...
 exit-address-family
```

bgperf2's FRR target only re-advertises MUP routes received from the
tester; it never originates ISD/DSD itself, so no `segment-routing srv6`
locator block is emitted (and bgpd runs with `-Z` anyway, which would
prevent zebra from owning it).

## Scale and where to run

`bgperf2` runs every container on the same host. ExaBGP is the most
likely bottleneck at high injection rates; for production-scale runs
(e.g. 100 peer x 1000 routes targeting 20K routes/sec ramp-up) use a
machine with enough cores rather than a developer workstation.

If ExaBGP itself caps the ramp-up rate, a GoBGP-based MUP injector is
planned as Phase 2.
