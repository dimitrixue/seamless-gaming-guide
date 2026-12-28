"""Shared admission check for an existing GTA plugin build; not a load test."""
import argparse
import hashlib
import json
from pathlib import Path
import re


def validate(plugin, reference=None):
    try:
        document = json.loads((plugin / 'bin/build-manifest.json').read_text('utf-8-sig'))
        if not isinstance(document, dict):
            raise ValueError('object required')
        for key, expected in {'schema_version': '1.0', 'artifact': 'GTAVTelemetryServer.dll',
                              'framework': '.NET Framework 4'}.items():
            if document.get(key) != expected:
                raise ValueError('invalid ' + key)
        for key in ('source_sha256', 'artifact_sha256', 'reference_sha256'):
            if not isinstance(document.get(key), str) or not re.fullmatch('[0-9a-f]{64}', document[key]):
                raise ValueError('invalid ' + key)
        version = document.get('reference_version')
        if not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+\.\d+\.\d+', version) or any(int(v) > 65535 for v in version.split('.')):
            raise ValueError('invalid reference_version')
        pairs = [('GTAVTelemetryServer.cs', 'source_sha256'), ('bin/GTAVTelemetryServer.dll', 'artifact_sha256')]
        for name, key in pairs:
            if hashlib.sha256((plugin / name).read_bytes()).hexdigest() != document[key]:
                raise ValueError('checksum mismatch: ' + key)
        if reference is not None and hashlib.sha256(Path(reference).read_bytes()).hexdigest() != document['reference_sha256']:
            raise ValueError('SDK checksum mismatch')
        return document
    except (OSError, ValueError, TypeError) as error:
        raise ValueError('Invalid plugin build manifest: ' + str(error)) from error


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--plugin', type=Path, required=True)
    parser.add_argument('--reference', type=Path)
    args = parser.parse_args()
    validate(args.plugin, args.reference)
