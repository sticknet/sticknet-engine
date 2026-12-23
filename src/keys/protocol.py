"""
The engine's single StickProtocol instance and the request-level helpers built on it.

Kept apart from keys/views.py so that serializers and views in other apps can import it without pulling in the
views module (which itself imports serializers).
"""
import logging

from django.conf import settings
from stick_protocol.stick_protocol import StickProtocol

from users.models import User, Device
from groups.models import Group

SESSION_LIFE_CYCLE = 300

stick_protocol = StickProtocol(User, Device, Group, SESSION_LIFE_CYCLE)

# Decisions of the audit-remediation checks (chain step, bundle authorisation, throttle). In shadow mode this is the
# only visible effect of a check; read it before flipping ENFORCE_BUNDLE_AUTH / ENFORCE_BUNDLE_THROTTLE.
audit_log = logging.getLogger('sticknet.audit')


def update_chain_step(request, stick_id=None):
    """
    Record the chain step the client reports after encrypting with its sticky session `stick_id`.

    Replaces the former `key.step = request.data['chain_step']` assignments. The library only moves the step
    forward and rejects malformed values, so a stale device can no longer rewind the step the user's other devices
    synchronise to. Returns True when the stored step advanced. A request without `chain_step` is a no-op.
    """
    data = request.data
    if stick_id is None:
        stick_id = data.get('stick_id')
    step = data.get('chain_step')
    if stick_id is None or step is None:
        return False
    advanced = stick_protocol.update_chain_step(request.user, stick_id, step)
    if not advanced:
        audit_log.info('chain_step ignored user=%s stick_id=%s step=%r path=%s',
                       request.user.id, stick_id, step, request.path)
    return advanced


def bundle_targets_denied(request, target_ids, stick_id=None):
    """
    Authorisation for PreKeyBundle fetches (audit S1, S3, S4). Returns the target ids the caller may not fetch.

    Logs every denial. Whether a denial is acted on is the view's decision, driven by settings.ENFORCE_BUNDLE_AUTH:
    off (shadow mode) serves the request unchanged, on refuses the denied targets.
    """
    denied = [str(t) for t in target_ids if not stick_protocol.is_authorized_for(request.user, t, stick_id)]
    if denied:
        audit_log.warning('bundle auth %s user=%s targets=%s stick_id=%s path=%s',
                          'denied' if settings.ENFORCE_BUNDLE_AUTH else 'would deny',
                          request.user.id, denied, stick_id, request.path)
    return denied


def stick_id_request_denied(request):
    """
    Membership checks for FetchUploadedSenderKeys (audit S3): every group in `groups_ids` must be one the caller
    belongs to or is invited to, every id in `connections_ids` must be a user the caller may start a session with,
    and a `party_id` must name a party the caller is part of. Returns the list of failing references.
    """
    data = request.data
    user = request.user
    failed = []
    for group_id in data.get('groups_ids') or []:
        if not (user.groups.filter(id=group_id).exists() or user.invited_groups.filter(id=group_id).exists()):
            failed.append('group:%s' % group_id)
    for connection_id in data.get('connections_ids') or []:
        if str(connection_id) == str(user.id):
            continue
        if not stick_protocol.is_authorized_for(user, connection_id):
            failed.append('connection:%s' % connection_id)
    party_id = data.get('party_id')
    if party_id and not stick_protocol.check_stick_id_authorization(user, str(party_id))[0]:
        failed.append('party:%s' % party_id)
    if failed:
        audit_log.warning('stick_id auth %s user=%s failed=%s path=%s',
                          'denied' if settings.ENFORCE_BUNDLE_AUTH else 'would deny',
                          user.id, failed, request.path)
    return failed
