#!/usr/bin/env python3
"""Inject BGP-MUP NLRIs into a local gobgpd over gRPC.

Reads a route file (one route per line, whitespace separated) and
issues `AddPath` against gobgpd on localhost:50051.  Avoids the
fork-per-route overhead of `gobgp global rib add` so we can use the
daemon's true sustained injection rate.

Route file format:
  t1st <ue-prefix> <rd> <teid> <qfi> <endpoint> <source> <rt>
  t2st <endpoint-addr> <rd> <teid> <rt> <mup-ec>

Example invocation:
  gobgp_mup_inject.py /config/routes.txt --workers 8
"""

import argparse
import sys
import threading
import time

import grpc

from api import gobgp_pb2
from api import gobgp_pb2_grpc
from api import attribute_pb2
from api import common_pb2
from api import extcom_pb2
from api import nlri_pb2


def _rd(value):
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


def _rt_two_octet(rt):
    asn_str, sub_str = rt.split(':', 1)
    return extcom_pb2.ExtendedCommunity(
        two_octet_as_specific=extcom_pb2.TwoOctetAsSpecificExtended(
            is_transitive=True,
            sub_type=0x02,  # Route Target
            asn=int(asn_str),
            local_admin=int(sub_str),
        ))


def _mup_ec_segment_id(value):
    # ASN:NN, 32-bit ASN + 16-bit value, sub-type 0 (Direct-Type SID).
    asn_str, sub_str = value.split(':', 1)
    return extcom_pb2.ExtendedCommunity(
        mup_extended=extcom_pb2.MUPExtended(
            sub_type=0x00,
            segment_id2=int(asn_str),
            segment_id4=int(sub_str),
        ))


def _path_for_t1st(fields, family, next_hop):
    # t1st <ue-prefix> <rd> <teid> <qfi> <endpoint> <source> <rt>
    ue, rd, teid, qfi, endpoint, source, rt = fields[1:8]
    prefix_value, prefix_len_str = ue.split('/')
    prefix_len = int(prefix_len_str)
    nlri = nlri_pb2.NLRI(
        mup_type_1_session_transformed=nlri_pb2.MUPType1SessionTransformedRoute(
            rd=_rd(rd),
            prefix=ue,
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
                communities=[_rt_two_octet(rt)])),
    ]
    return gobgp_pb2.Path(family=family, nlri=nlri, pattrs=pattrs)


def _path_for_t2st(fields, family, next_hop):
    # t2st <endpoint-addr> <rd> <teid> <rt> <mup-ec>
    ep, rd, teid, rt, mup_ec = fields[1:6]
    nlri = nlri_pb2.NLRI(
        mup_type_2_session_transformed=nlri_pb2.MUPType2SessionTransformedRoute(
            rd=_rd(rd),
            endpoint_address_length=32,
            endpoint_address=ep,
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
                    _rt_two_octet(rt),
                    _mup_ec_segment_id(mup_ec),
                ])),
    ]
    return gobgp_pb2.Path(family=family, nlri=nlri, pattrs=pattrs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('route_file')
    ap.add_argument('--host', default='127.0.0.1:50051')
    ap.add_argument('--next-hop', default='0.0.0.0',
                    help='next-hop placeholder (rewritten by gobgpd per-peer)')
    ap.add_argument('--workers', type=int, default=4)
    args = ap.parse_args()

    family = common_pb2.Family(afi=common_pb2.Family.AFI_IP,
                               safi=common_pb2.Family.SAFI_MUP)
    channel = grpc.insecure_channel(args.host)
    stub = gobgp_pb2_grpc.GoBgpServiceStub(channel)

    with open(args.route_file) as f:
        routes = [line.strip() for line in f if line.strip()]

    total = len(routes)
    counters = {'sent': 0, 'err': 0}
    counters_lock = threading.Lock()

    def worker(rows):
        local_sent = 0
        local_err = 0
        for line in rows:
            fields = line.split()
            try:
                if fields[0] == 't1st':
                    path = _path_for_t1st(fields, family, args.next_hop)
                elif fields[0] == 't2st':
                    path = _path_for_t2st(fields, family, args.next_hop)
                else:
                    raise ValueError('bad route type: ' + fields[0])
                stub.AddPath(gobgp_pb2.AddPathRequest(
                    table_type=gobgp_pb2.TABLE_TYPE_GLOBAL,
                    path=path,
                ))
                local_sent += 1
            except Exception as e:
                local_err += 1
                if local_err <= 3:
                    print('add failed:', e, file=sys.stderr)
        with counters_lock:
            counters['sent'] += local_sent
            counters['err'] += local_err

    nw = max(1, args.workers)
    shards = [routes[i::nw] for i in range(nw)]
    threads = [threading.Thread(target=worker, args=(s,)) for s in shards]
    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - start
    rate = counters['sent'] / elapsed if elapsed > 0 else 0
    print('sent={sent} err={err} total={total} elapsed={el:.3f}s rate={rate:.1f}/s'.format(
        sent=counters['sent'], err=counters['err'], total=total,
        el=elapsed, rate=rate))


if __name__ == '__main__':
    main()
