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
from notifications.models import ConnectionRequest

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


def authorization_context(user):
    """
    Everything the per-target authorisation rule needs, fetched once per request: the ids of every user the caller
    may start a session with, and the ids of users who blocked the caller. Mirrors `StickProtocol.is_authorized_for`
    (connection either way, common group, pending group invitation either way) and adds the one relation the
    protocol library does not model: a pending connection request either way. The app fetches the other user's
    bundle right after sending a request and again while accepting one, before the connection row exists.

    About seven queries however many targets a request names; the library helper costs that many per target.
    """
    my_group_ids = list(user.groups.values_list('id', flat=True))
    my_invited_ids = list(user.invited_groups.values_list('id', flat=True))
    allowed = set()
    allowed.update(map(str, user.connections.values_list('id', flat=True)))
    allowed.update(map(str, User.objects.filter(connections=user).values_list('id', flat=True)))
    allowed.update(map(str, ConnectionRequest.objects.filter(from_user=user).values_list('to_user_id', flat=True)))
    allowed.update(map(str, ConnectionRequest.objects.filter(to_user=user).values_list('from_user_id', flat=True)))
    if my_group_ids:
        allowed.update(map(str, User.objects.filter(groups__in=my_group_ids).values_list('id', flat=True)))
        allowed.update(map(str, User.objects.filter(invited_groups__in=my_group_ids).values_list('id', flat=True)))
    if my_invited_ids:
        allowed.update(map(str, User.objects.filter(groups__in=my_invited_ids).values_list('id', flat=True)))
    blocked_by = set(map(str, user.blocked_by.values_list('id', flat=True)))
    return allowed, blocked_by


def is_authorized_for(user, member_id, stick_id=None, context=None):
    """
    Whether `user` may fetch key material of `member_id`: self, any relation in `authorization_context`, or, when a
    `stick_id` is given, both being participants of that session (the library's session rule, which covers members
    joined only through a Party). A user blocked by the target is never authorised. Unknown ids are refused.
    """
    member_id = str(member_id)
    if member_id == str(user.id):
        return True
    allowed, blocked_by = context if context is not None else authorization_context(user)
    if member_id in blocked_by:
        return False
    if member_id in allowed:
        return True
    if isinstance(stick_id, str) and stick_id and User.objects.filter(id=member_id).exists():
        member = User.objects.get(id=member_id)
        caller_in_session, _ = stick_protocol.check_stick_id_authorization(user, stick_id)
        member_in_session, _ = stick_protocol.check_stick_id_authorization(member, stick_id)
        return caller_in_session and member_in_session
    return False


def bundle_targets_denied(request, target_ids, stick_id=None):
    """
    Authorisation for PreKeyBundle fetches (audit S1, S3, S4). Returns the target ids the caller may not fetch.

    Logs every denial. Whether a denial is acted on is the view's decision, driven by settings.ENFORCE_BUNDLE_AUTH:
    off (shadow mode) serves the request unchanged, on refuses the denied targets.
    """
    context = authorization_context(request.user)
    denied = [str(t) for t in target_ids if not is_authorized_for(request.user, t, stick_id, context)]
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

    The connection check is what stops a caller from creating a Party around an arbitrary user and then using that
    Party's stick_id to pass the session rule on a bundle fetch.
    """
    data = request.data
    user = request.user
    failed = []
    for group_id in data.get('groups_ids') or []:
        if not (user.groups.filter(id=group_id).exists() or user.invited_groups.filter(id=group_id).exists()):
            failed.append('group:%s' % group_id)
    connections_ids = [c for c in (data.get('connections_ids') or []) if str(c) != str(user.id)]
    if connections_ids:
        context = authorization_context(user)
        for connection_id in connections_ids:
            if not is_authorized_for(user, connection_id, None, context):
                failed.append('connection:%s' % connection_id)
    party_id = data.get('party_id')
    if party_id and not stick_protocol.check_stick_id_authorization(user, str(party_id))[0]:
        failed.append('party:%s' % party_id)
    if failed:
        audit_log.warning('stick_id auth %s user=%s failed=%s path=%s',
                          'denied' if settings.ENFORCE_BUNDLE_AUTH else 'would deny',
                          user.id, failed, request.path)
    return failed
