# Copyright (C) 2026 Nippon Telegraph and Telephone Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.

"""Phase 2 BGP-MUP injector: rustybgpd in a per-peer container plus a
host-side gRPC client that fans out `AddPath` calls in parallel.

The container holds a single BGP-MUP session toward the target and
nothing else.  Route injection runs on the bgperf2 host (or any peer
container scheduler thread) with a persistent gRPC channel, avoiding
the fork-per-route overhead of `gobgp global rib add`.

The host reaches each tester at `<tester-IP>:50051` via the bgperf2
docker bridge.  rustybgpd's gRPC server listens on `0.0.0.0:50051`,
which is the container's bridge-side IP.
"""

import os
import threading
import time

import netaddr
import toml

from base import Tester
from rustybgp import RustyBGP


# Path patched at runtime so the generated stubs and grpcio are picked
# up from the bgperf2 venv.  The stubs are checked in under grpc_stubs/.
_STUBS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'grpc_stubs')


def _stub_path():
    return _STUBS_DIR


def _load_grpc():
    """Late-import grpc + generated stubs (avoid import cost when MUP
    mode isn't requested)."""
    import sys
    if _stub_path() not in sys.path:
        sys.path.insert(0, _stub_path())
    import grpc
    from api import gobgp_pb2, gobgp_pb2_grpc
    from api import attribute_pb2, common_pb2, extcom_pb2, nlri_pb2
    return {
        'grpc': grpc,
        'gobgp_pb2': gobgp_pb2,
        'gobgp_pb2_grpc': gobgp_pb2_grpc,
        'attribute_pb2': attribute_pb2,
        'common_pb2': common_pb2,
        'extcom_pb2': extcom_pb2,
        'nlri_pb2': nlri_pb2,
    }


def _strip_prefix_len(path):
    return path.split('/', 1)[0]


def _build_rd(common_pb2, value):
    asn_str, sub_str = value.split(':', 1)
    sub = int(sub_str)
    if '.' in asn_str:
        return common_pb2.RouteDistinguisher(
            ipv4_address=common_pb2.RouteDistinguisherIPAddress(
                admin=asn_str, assigned=sub))
    asn = int(asn_str)
    if asn > 0xFFFF:
        return common_pb2.RouteDistinguisher(
            four_octet_asn=common_pb2.RouteDistinguisherFourOctetASN(
                admin=asn, assigned=sub))
    return common_pb2.RouteDistinguisher(
        two_octet_asn=common_pb2.RouteDistinguisherTwoOctetASN(
            admin=asn, assigned=sub))


def _build_rt(extcom_pb2, rt):
    asn_str, sub_str = rt.split(':', 1)
    return extcom_pb2.ExtendedCommunity(
        two_octet_as_specific=extcom_pb2.TwoOctetAsSpecificExtended(
            is_transitive=True,
            sub_type=0x02,  # Route Target
            asn=int(asn_str),
            local_admin=int(sub_str),
        ))


def _build_mup_ec(extcom_pb2, value):
    asn_str, sub_str = value.split(':', 1)
    return extcom_pb2.ExtendedCommunity(
        mup_extended=extcom_pb2.MUPExtended(
            sub_type=0x00,
            segment_id2=int(asn_str),
            segment_id4=int(sub_str),
        ))


def _build_path_t1st(mods, family, next_hop, ue_prefix, rd, teid, qfi,
                     endpoint, source, rt):
    nlri_pb2 = mods['nlri_pb2']
    attribute_pb2 = mods['attribute_pb2']
    common_pb2 = mods['common_pb2']
    extcom_pb2 = mods['extcom_pb2']
    gobgp_pb2 = mods['gobgp_pb2']
    nlri = nlri_pb2.NLRI(
        mup_type_1_session_transformed=nlri_pb2.MUPType1SessionTransformedRoute(
            rd=_build_rd(common_pb2, rd),
            prefix=ue_prefix,
            teid=int(teid),
            qfi=int(qfi),
            endpoint_address_length=32,
            endpoint_address=endpoint,
            source_address_length=32,
            source_address=source,
        ))
    pattrs = [
        attribute_pb2.Attribute(
            origin=attribute_pb2.OriginAttribute(origin=2)),
        attribute_pb2.Attribute(
            next_hop=attribute_pb2.NextHopAttribute(next_hop=next_hop)),
        attribute_pb2.Attribute(
            extended_communities=attribute_pb2.ExtendedCommunitiesAttribute(
                communities=[_build_rt(extcom_pb2, rt)])),
    ]
    return gobgp_pb2.Path(family=family, nlri=nlri, pattrs=pattrs)


def _build_path_t2st(mods, family, next_hop, endpoint_addr, rd, teid, rt,
                     mup_ec):
    nlri_pb2 = mods['nlri_pb2']
    attribute_pb2 = mods['attribute_pb2']
    common_pb2 = mods['common_pb2']
    extcom_pb2 = mods['extcom_pb2']
    gobgp_pb2 = mods['gobgp_pb2']
    nlri = nlri_pb2.NLRI(
        mup_type_2_session_transformed=nlri_pb2.MUPType2SessionTransformedRoute(
            rd=_build_rd(common_pb2, rd),
            endpoint_address_length=32,
            endpoint_address=endpoint_addr,
            teid=int(teid),
        ))
    pattrs = [
        attribute_pb2.Attribute(
            origin=attribute_pb2.OriginAttribute(origin=2)),
        attribute_pb2.Attribute(
            next_hop=attribute_pb2.NextHopAttribute(next_hop=next_hop)),
        attribute_pb2.Attribute(
            extended_communities=attribute_pb2.ExtendedCommunitiesAttribute(
                communities=[
                    _build_rt(extcom_pb2, rt),
                    _build_mup_ec(extcom_pb2, mup_ec),
                ])),
    ]
    return gobgp_pb2.Path(family=family, nlri=nlri, pattrs=pattrs)


class RustyBGPMUPTester(Tester, RustyBGP):

    CONTAINER_NAME_PREFIX = 'bgperf_rustybgp_mup_tester_'
    CONFIG_FILE_NAME = 'rustybgpd.conf'

    def __init__(self, name, host_dir, conf, image='bgperf/rustybgp'):
        super(RustyBGPMUPTester, self).__init__(name, host_dir, conf, image)

    def configure_neighbors(self, target_conf):
        peers = list(self.conf.get('neighbors', {}).values())
        if len(peers) != 1:
            raise ValueError(
                'RustyBGPMUPTester expects exactly one neighbor per '
                'container (got {0})'.format(len(peers)))
        peer = peers[0]

        cfg = {
            'global': {
                'config': {
                    'as': peer['as'],
                    'router-id': peer['router-id'],
                    'port': -1,  # disable BGP listen socket; outbound only
                },
            },
            'neighbors': [
                {
                    'config': {
                        'neighbor-address': target_conf['local-address'],
                        'peer-as': target_conf['as'],
                    },
                    'transport': {
                        'config': {
                            'local-address': peer['local-address'],
                        },
                    },
                    'afi-safis': [
                        {'config': {'afi-safi-name': 'ipv4-mup'}},
                    ],
                },
            ],
        }
        with open('{0}/{1}'.format(self.host_dir, self.CONFIG_FILE_NAME), 'w') as f:
            f.write(toml.dumps(cfg))

    def get_startup_cmd(self):
        peer = list(self.conf.get('neighbors', {}).values())[0]
        wait_timeout = (self.conf.get('mup') or {}).get('session-wait-secs', 60)
        # All routes come in over the gRPC channel from the bgperf2 host
        # (see RustyBGPMUPTester.inject_routes_from_host).  The container
        # only runs rustybgpd; bgperf2.bench() asks each tester to inject
        # in parallel threads after every session is established.
        return '\n'.join([
            '#!/bin/bash',
            'ulimit -n 65536',
            '(RUST_BACKTRACE=1 /root/rustybgpd -f {guest}/{cfg} '
            '> {guest}/rustybgpd.log 2>&1) &'.format(
                guest=self.guest_dir, cfg=self.CONFIG_FILE_NAME),
            'for i in $(seq 1 {wait}); do '
            'if /root/gobgp neighbor 2>/dev/null | grep -q Establ; then break; fi; '
            'sleep 1; done'.format(wait=wait_timeout),
            'echo started {0}'.format(self.name),
        ])

    # -- host-side injection -------------------------------------------------

    def inject_routes_from_host(self, target_conf, on_progress=None):
        """Open one gRPC channel toward this tester's daemon and stream
        MUP NLRIs over it.  Intended to be called from a worker thread
        on the bgperf2 host so all testers can be fed in parallel.
        """
        peer = list(self.conf.get('neighbors', {}).values())[0]
        mup_conf = self.conf.get('mup') or {}
        route_type = mup_conf.get('route-type', 't1st')
        rd = mup_conf.get('rd-base', '100:100')
        rt = mup_conf.get('rt-base', '65001:1')
        qfi = mup_conf.get('qfi', 9)
        endpoint_base = netaddr.IPAddress(mup_conf.get('endpoint-base', '10.99.0.0'))
        rt_asn = rt.split(':')[0]
        source = peer['local-address']
        mup_offset = peer.get('mup-offset', 0)

        mods = _load_grpc()
        common_pb2 = mods['common_pb2']
        gobgp_pb2 = mods['gobgp_pb2']
        family = common_pb2.Family(
            afi=common_pb2.Family.AFI_IP,
            safi=common_pb2.Family.SAFI_MUP)

        target = '{0}:50051'.format(peer['local-address'])
        channel = mods['grpc'].insecure_channel(target)
        stub = mods['gobgp_pb2_grpc'].GoBgpServiceStub(channel)

        sent = 0
        for idx, path in enumerate(peer['paths']):
            teid = mup_offset + idx + 1
            endpoint = str(endpoint_base + mup_offset + idx)
            if route_type == 't1st':
                p = _build_path_t1st(
                    mods, family, source,
                    ue_prefix=path, rd=rd, teid=teid, qfi=qfi,
                    endpoint=endpoint, source=source, rt=rt)
            elif route_type == 't2st':
                mup_ec = '{0}:{1}'.format(rt_asn, teid)
                p = _build_path_t2st(
                    mods, family, source,
                    endpoint_addr=_strip_prefix_len(path), rd=rd,
                    teid=teid, rt=rt, mup_ec=mup_ec)
            else:
                raise ValueError(
                    'unsupported mup route-type: {0}'.format(route_type))
            stub.AddPath(gobgp_pb2.AddPathRequest(
                table_type=gobgp_pb2.TABLE_TYPE_GLOBAL,
                path=p,
            ))
            sent += 1
            if on_progress and sent % 1000 == 0:
                on_progress(sent)
        channel.close()
        return sent


def inject_all_testers(testers, target_conf):
    """Fan injection out across `testers` using a thread per tester.

    gRPC's C extension releases the GIL during socket I/O, so Python
    threads can drive many concurrent streams in parallel.
    """
    results = {}
    errors = {}
    threads = []

    def runner(t):
        try:
            results[t.name] = t.inject_routes_from_host(target_conf)
        except Exception as e:
            errors[t.name] = e

    eligible = [t for t in testers if hasattr(t, 'inject_routes_from_host')]
    start = time.monotonic()
    for t in eligible:
        th = threading.Thread(target=runner, args=(t,), daemon=True)
        th.start()
        threads.append(th)
    for th in threads:
        th.join()
    elapsed = time.monotonic() - start
    total_sent = sum(results.values())
    return {
        'sent': total_sent,
        'errors': errors,
        'elapsed': elapsed,
        'rate': total_sent / elapsed if elapsed > 0 else 0.0,
    }
