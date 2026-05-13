# Copyright (C) 2016 Nippon Telegraph and Telephone Corporation.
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
# See the License for the specific language governing permissions and
# limitations under the License.

from base import Tester
from exabgp import ExaBGP
from bird import BIRD
from  settings import dckr
from subprocess import check_output, Popen, PIPE
import netaddr


def _strip_prefix_len(path):
    return path.split('/', 1)[0]


def _gen_mup_t1st_line(ue_prefix, rd, teid, qfi, endpoint, source, next_hop, rt):
    return (
        "      mup mup-t1st {ue} rd {rd} teid {teid} qfi {qfi} "
        "endpoint {ep} source {src} next-hop {nh} "
        "extended-community [ target:{rt} ];\n"
    ).format(ue=ue_prefix, rd=rd, teid=teid, qfi=qfi,
             ep=endpoint, src=source, nh=next_hop, rt=rt)


def _gen_mup_t2st_line(endpoint_addr, rd, teid, next_hop, rt, mup_ec):
    return (
        "      mup mup-t2st {ep} rd {rd} teid {teid}/32 "
        "next-hop {nh} extended-community [ target:{rt} mup:{mup_ec} ];\n"
    ).format(ep=endpoint_addr, rd=rd, teid=teid,
             nh=next_hop, rt=rt, mup_ec=mup_ec)


class ExaBGPTester(Tester, ExaBGP):

    CONTAINER_NAME_PREFIX = 'bgperf_exabgp_tester_'

    def __init__(self, name, host_dir, conf, image='bgperf/exabgp'):
        super(ExaBGPTester, self).__init__(name, host_dir, conf, image)

    def configure_neighbors(self, target_conf):
        peers = list(self.conf.get('neighbors', {}).values())
        mup_conf = self.conf.get('mup')

        for p in peers:
            with open('{0}/{1}.conf'.format(self.host_dir, p['router-id']), 'w') as f:
                local_address = p['local-address']
                if mup_conf:
                    self._write_mup_neighbor(f, p, target_conf, local_address, mup_conf)
                else:
                    self._write_unicast_neighbor(f, p, target_conf, local_address)

    def _write_unicast_neighbor(self, f, p, target_conf, local_address):
        config = '''neighbor {0} {{
    peer-as {1};
    router-id {2};
    local-address {3};
    local-as {4};
    static {{
'''.format(target_conf['local-address'], target_conf['as'],
           p['router-id'], local_address, p['as'])
        f.write(config)
        for path in p['paths']:
            f.write('      route {0} next-hop {1};\n'.format(path, local_address))
        f.write('''   }
}''')

    def _write_mup_neighbor(self, f, p, target_conf, local_address, mup_conf):
        config = '''neighbor {0} {{
    peer-as {1};
    router-id {2};
    local-address {3};
    local-as {4};
    family {{
        ipv4 mup;
    }}
    announce {{
        ipv4 {{
'''.format(target_conf['local-address'], target_conf['as'],
           p['router-id'], local_address, p['as'])
        f.write(config)

        route_type = mup_conf.get('route-type', 't1st')
        rd = mup_conf['rd-base']
        rt = mup_conf['rt-base']
        qfi = mup_conf.get('qfi', 9)
        endpoint_base = netaddr.IPAddress(mup_conf['endpoint-base'])
        rt_asn = rt.split(':')[0]
        mup_offset = p.get('mup-offset', 0)

        for idx, path in enumerate(p['paths']):
            teid = mup_offset + idx + 1
            endpoint = str(endpoint_base + mup_offset + idx)
            if route_type == 't1st':
                f.write(_gen_mup_t1st_line(
                    ue_prefix=path, rd=rd, teid=teid, qfi=qfi,
                    endpoint=endpoint, source=local_address,
                    next_hop=local_address, rt=rt))
            elif route_type == 't2st':
                mup_ec = '{0}:{1}'.format(rt_asn, teid)
                f.write(_gen_mup_t2st_line(
                    endpoint_addr=_strip_prefix_len(path), rd=rd,
                    teid=teid, next_hop=local_address,
                    rt=rt, mup_ec=mup_ec))
            else:
                raise ValueError('unsupported mup route-type: {0}'.format(route_type))

        f.write('''        }
    }
}''')

    def get_startup_cmd(self):
        startup = ['''#!/bin/bash
ulimit -n 65536''']
        peers = list(self.conf.get('neighbors', {}).values())
        # ExaBGP 5.x reorganised the CLI into subcommands and silently
        # drops the `[exabgp.daemon]` env section, so we go via an
        # explicit env file plus the `server -d` form.
        for p in peers:
            env_path = '{0}/{1}.env'.format(self.guest_dir, p['router-id'])
            startup.append('''cat > {env} <<'EOF'
[exabgp.daemon]
daemonize = true
user = 'root'

[exabgp.log]
destination = '{0}/{1}.log'
all = true
EOF'''.format(self.guest_dir, p['router-id'], env=env_path))
            startup.append('EXABGP_ENVFILE={env} exabgp server -d {0}/{1}.conf'.format(
                self.guest_dir, p['router-id'], env=env_path))
        return '\n'.join(startup)


class BIRDTester(Tester, BIRD):

    CONTAINER_NAME_PREFIX = 'bgperf_bird_tester_'

    def __init__(self, name, host_dir, conf, image='bgperf/bird'):
        super(BIRDTester, self).__init__('bgperf_bird_' + name, host_dir, conf, image)

    def configure_neighbors(self, target_conf):
        peers = list(self.conf.get('neighbors', {}).values())

        for p in peers:
            with open('{0}/{1}.conf'.format(self.host_dir, p['router-id']), 'w') as f:
                local_address = p['local-address']
                config = '''log "{5}/{2}.log" all;
#debug protocols all;
debug protocols {{states}};
router id {2};
protocol device {{}}
protocol bgp {{
    #hold time 5;
    source address {3};
    connect delay time 1;
    interface "eth0";
    strict bind;
    ipv4 {{ import none; export all; }};
    local {3} as {4};
neighbor {0} as {1};
}}
protocol static {{ ipv4;
'''.format(target_conf['local-address'], target_conf['as'],
               p['router-id'], local_address, p['as'], self.guest_dir)
                f.write(config)
                for path in p['paths']:
                    f.write('      route {0} via {1};\n'.format(path, local_address))
                f.write('}')

    def get_startup_cmd(self):
        startup = [f'''#!/bin/bash
ulimit -n 65536
#sleep 2
#(ip link; ip addr) > {self.guest_dir}/ip-a.log
''']
        peers = list(self.conf.get('neighbors', {}).values())
        for p in peers:
            startup.append('''bird -c {0}/{1}.conf -s {0}/{1}.ctl >>{0}/{1}.log 2>&1\n'''.format(self.guest_dir, p['router-id']))
        return '\n'.join(startup)

    def find_errors():
        grep1 = Popen(('grep RMT /tmp/bgperf2/tester/*.log'), shell=True, stdout=PIPE)
        grep2 = Popen(('grep', '-v', 'NEXT_HOP'), stdin=grep1.stdout, stdout=PIPE)
        errors = check_output(('wc', '-l'), stdin=grep2.stdout)
        grep1.wait()
        grep2.wait()
        return errors.decode('utf-8').strip()