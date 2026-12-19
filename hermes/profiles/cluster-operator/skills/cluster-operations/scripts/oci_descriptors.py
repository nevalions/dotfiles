#!/usr/bin/env python3
"""Cluster-operations only: bounded offline OCI identity/descriptor projection.

Input is exact registry manifest bytes, NOT config or provenance JSON.
No fetching, signature validation, SLSA verification or rollout claims.
Caller must retain producer exit status, suppress producer stderr and supply
--upstream-status; never pipe a failing producer without retaining its status.
"""
import hashlib
import json
import re
import sys

INDEX = 'application/vnd.oci.image.index.v1+json'
MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
LIMIT = 1048576

def main():
    try:
        # Fixed CLI avoids argparse echoing arbitrary raw arguments on failure.
        if len(sys.argv) != 5 or sys.argv[1] != '--digest' or sys.argv[3] != '--upstream-status':
            raise ValueError()
        expected = sys.argv[2]
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', expected):
            raise ValueError()
        if not re.fullmatch(r'0|[1-9][0-9]{0,2}', sys.argv[4]) or int(sys.argv[4]) > 255:
            raise ValueError()
        status = int(sys.argv[4])
        if status:
            print('NOT_VERIFIED: producer_exit=' + str(status), file=sys.stderr)
            return status
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT or 'sha256:' + hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError()
        obj = json.loads(raw)
        if not isinstance(obj, dict) or type(obj.get('schemaVersion')) is not int or obj['schemaVersion'] != 2:
            raise ValueError()
        media = obj.get('mediaType')
        if media not in (INDEX, MANIFEST):
            raise ValueError()
        output = {'kind': 'index' if media == INDEX else 'platform_manifest',
                  'digest': expected, 'digest_basis': 'sha256_exact_input_bytes',
                  'provenance_verified': False, 'descriptors': []}
        if media == INDEX:
            rows = obj.get('manifests')
            if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
                raise ValueError()
            for row in rows:
                if not isinstance(row, dict) or row.get('mediaType') not in (INDEX, MANIFEST):
                    raise ValueError()
                digest, size = row.get('digest'), row.get('size')
                if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest) or type(size) is not int or not 0 < size <= LIMIT:
                    raise ValueError()
                platform = row.get('platform')
                selected = {}
                if platform is not None:
                    if not isinstance(platform, dict):
                        raise ValueError()
                    for key in ('os', 'architecture', 'variant'):
                        value = platform.get(key)
                        if value is not None:
                            if not isinstance(value, str) or not re.fullmatch(r'[a-z0-9_.-]{1,32}', value):
                                raise ValueError()
                            selected[key] = value
                kind = 'index_descriptor' if row['mediaType'] == INDEX else 'unclassified_manifest_descriptor'
                if kind != 'index_descriptor' and selected.get('os') in ('linux', 'windows') and selected.get('architecture') in ('amd64', 'arm64', 'arm', '386', 'ppc64le', 's390x', 'riscv64'):
                    kind = 'platform_manifest_descriptor'
                output['descriptors'].append({'kind':kind,'digest':digest,'size':size,'platform':selected})
        print(json.dumps(output, separators=(',', ':')))
        return 0
    except Exception:
        print('NOT_VERIFIED: invalid_oci_descriptor_evidence', file=sys.stderr)
        return 1

if __name__ == '__main__':
    sys.exit(main())
