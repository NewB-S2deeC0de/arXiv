"""Default notebook mode binds verification/handoff to the current reviewed result."""
from .common import digest,need,safe_path,sha,strict_load
from .preflight import validate_result
from .publish import verify_snapshot,public_paths,handoff


def remember_snapshot(result,snapshot,*,config_hash):
    validate_result(result,config_hash)
    snapshot=safe_path(snapshot);marker=verify_snapshot(snapshot)
    provenance=strict_load(snapshot/'provenance.json')
    need(provenance['evidence_seal']==result['provenance']['evidence_seal'] and provenance['config_hash']==config_hash,'snapshot_audit_mismatch')
    return {'snapshot':str(snapshot),'result_seal':result['seal'],'evidence_seal':result['provenance']['evidence_seal'],
            'config_hash':config_hash,'checksums':dict(marker['checksums']),'marker_sha256':sha(snapshot/'complete.json')}


def verify_current(result,snapshot,binding,*,config_hash,frozen_confirmed):
    need(frozen_confirmed is True,'operator_freeze_attestation_required')
    need(result is not None and snapshot is not None and binding is not None,'no_current_snapshot_binding')
    validate_result(result,config_hash)
    need(binding['config_hash']==config_hash and binding['result_seal']==result['seal']
         and binding['evidence_seal']==result['provenance']['evidence_seal'],'snapshot_result_changed')
    snapshot=safe_path(snapshot)
    need(str(snapshot)==binding['snapshot'],'snapshot_path_changed')
    marker=verify_snapshot(snapshot)
    need(marker['checksums']==binding['checksums'] and sha(snapshot/'complete.json')==binding['marker_sha256'],'independent_snapshot_expectations_changed')
    return marker


def handoff_current(result,snapshot,binding,destination,*,config_hash,frozen_confirmed):
    verify_current(result,snapshot,binding,config_hash=config_hash,frozen_confirmed=frozen_confirmed)
    return handoff(snapshot,destination)
