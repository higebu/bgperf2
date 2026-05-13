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

from base import *
import yaml
import json

class GoBGP(Container):

    CONTAINER_NAME = None
    GUEST_DIR = '/root/config'

    def __init__(self, host_dir, conf, image='bgperf/gobgp'):
        super(GoBGP, self).__init__(self.CONTAINER_NAME, image, host_dir, self.GUEST_DIR, conf)

    @classmethod
    def build_image(cls, force=False, tag='bgperf/gobgp', checkout='HEAD', nocache=False):
        cls.dockerfile = '''
FROM golang:latest
WORKDIR /root
RUN git clone https://github.com/osrg/gobgp.git && cd gobgp && go mod download
RUN cd gobgp && go install ./cmd/gobgpd
RUN cd gobgp && go install ./cmd/gobgp
RUN rm -rf /root/gobgp && cp /go/bin/gobgp /root/gobgp
'''.format(checkout)
        super(GoBGP, cls).build_image(force, tag, nocache)


class GoBGPTarget(GoBGP, Target):

    CONTAINER_NAME = 'bgperf_gobgp_target'
    CONFIG_FILE_NAME = 'gobgpd.conf'
    DYNAMIC_NEIGHBORS = True

    def _is_mup(self):
        mup_conf = self.conf.get('mup') or self.scenario_global_conf.get('mup')
        return bool(mup_conf)

    def write_config(self):

        mup_enabled = self._is_mup()

        config = {}
        config['global'] = {
            'config': {
                'as': self.conf['as'],
                'router-id': self.conf['router-id']
            },
        }
        if 'policy' in self.scenario_global_conf:
            config['policy-definitions'] = []
            config['defined-sets'] = {
                    'prefix-sets': [],
                    'bgp-defined-sets': {
                        'as-path-sets': [],
                        'community-sets': [],
                        'ext-community-sets': [],
                    },
            }
            for k, v in self.scenario_global_conf['policy'].items():
                conditions = {
                    'bgp-conditions': {},
                }
                for i, match in enumerate(v['match']):
                    n = '{0}_match_{1}'.format(k, i)
                    if match['type'] == 'prefix':
                        config['defined-sets']['prefix-sets'].append({
                            'prefix-set-name': n,
                            'prefix-list': [{'ip-prefix': p} for p in match['value']]
                        })
                        conditions['match-prefix-set'] = {'prefix-set': n}
                    elif match['type'] == 'as-path':
                        config['defined-sets']['bgp-defined-sets']['as-path-sets'].append({
                            'as-path-set-name': n,
                            'as-path-list': match['value'],
                        })
                        conditions['bgp-conditions']['match-as-path-set'] = {'as-path-set': n}
                    elif match['type'] == 'community':
                        config['defined-sets']['bgp-defined-sets']['community-sets'].append({
                            'community-set-name': n,
                            'community-list': match['value'],
                        })
                        conditions['bgp-conditions']['match-community-set'] = {'community-set': n}
                    elif match['type'] == 'ext-community':
                        config['defined-sets']['bgp-defined-sets']['ext-community-sets'].append({
                            'ext-community-set-name': n,
                            'ext-community-list': match['value'],
                        })
                        conditions['bgp-conditions']['match-ext-community-set'] = {'ext-community-set': n}

                config['policy-definitions'].append({
                    'name': k,
                    'statements': [{'name': k, 'conditions': conditions, 'actions': {'route-disposition': True}}],
                })


        def gen_neighbor_config(n):
            c = {'config': {'neighbor-address': n['local-address'], 'peer-as': n['as']},
                 'transport': {'config': {'local-address': self.conf['local-address']}},
                 #'route-server': {'config': {'route-server-client': True}}
                 }
            if mup_enabled:
                c['afi-safis'] = [{'config': {'afi-safi-name': 'ipv4-mup'}}]
            if not mup_enabled and 'filter' in n:
                a = {}
                if 'in' in n['filter']:
                    a['import-policy-list'] = n['filter']['in']
                    a['default-import-policy'] = 'accept-route'
                if 'out' in n['filter']:
                    a['export-policy-list'] = n['filter']['out']
                    a['default-export-policy'] = 'accept-route'
                c['apply-policy'] = {'config': a}
            return c

        if self.DYNAMIC_NEIGHBORS:
            peer_group = {'config': {'peer-group-name': 'everything'},
                          'timers': {'config': {'hold-time': 90}}}
            if mup_enabled:
                peer_group['afi-safis'] = [{'config': {'afi-safi-name': 'ipv4-mup'}}]
            config['peer-groups'] = [peer_group]
            config['dynamic-neighbors'] = [{'config': {'prefix': '10.0.0.0/8', 'peer-group': 'everything'}}]
        else:
            config['neighbors'] = [gen_neighbor_config(n) for n in list(flatten(list(t.get('neighbors', {}).values()) for t in self.scenario_global_conf['testers'])) + [self.scenario_global_conf['monitor']]]
        with open('{0}/{1}'.format(self.host_dir, self.CONFIG_FILE_NAME), 'w') as f:
            f.write(yaml.dump(config, default_flow_style=False))
        return config

    def get_startup_cmd(self):
        return '\n'.join(
            ['#!/bin/bash',
             'ulimit -n 65536',
             'gobgpd -t yaml -f {guest_dir}/{config_file_name} -l {debug_level} > {guest_dir}/gobgpd.log 2>&1']
        ).format(
            guest_dir=self.guest_dir,
            config_file_name=self.CONFIG_FILE_NAME,
            debug_level='info')

    def get_version_cmd(self):
        return "gobgpd --version"

    def exec_version_cmd(self):
        ret = super().exec_version_cmd()
        return ret.split(' ')[2].strip('\n')


    def _select_afi_safi(self, afi_safis):
        target_name = 'ipv4-mup' if self._is_mup() else None
        if target_name:
            for entry in afi_safis:
                if entry.get('config', {}).get('afi_safi_name') == target_name:
                    return entry
        return afi_safis[0] if afi_safis else None

    def get_neighbors_state(self):
        neighbors_accepted = {}
        neighbors_received = {}
        try:
            raw = self.local("/root/gobgp neighbor -j")
            if not raw:
                return neighbors_received, neighbors_accepted
            data = json.loads(raw.decode('utf-8'))
        except (json.JSONDecodeError, AttributeError):
            return neighbors_received, neighbors_accepted

        # The CLI returns a list of neighbors on success, or a dict like
        # {"error": "rpc error: code = Unimplemented ..."} when the daemon
        # (e.g. rustybgpd with an older bundled gobgp client) does not
        # implement ListPeer.  Treat the latter as "no per-peer view".
        if not isinstance(data, list):
            return neighbors_received, neighbors_accepted

        for neighbor in data:
            if not isinstance(neighbor, dict):
                continue
            state_dict = neighbor.get('state') or {}
            addr = state_dict.get('neighbor_address')
            if not addr:
                continue
            afi_safis = neighbor.get('afi_safis') or []
            entry = self._select_afi_safi(afi_safis)
            af_state = (entry or {}).get('state', {})
            neighbors_accepted[addr] = af_state.get('accepted', 0)
            neighbors_received[addr] = af_state.get('received', 0)

        return neighbors_received, neighbors_accepted

## Caveats
#   I don't think accepting policy is configured correctly. it 
#    doesn't seem to be applied to the neighobr