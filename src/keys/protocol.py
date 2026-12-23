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
        audit_log.info('chain_step ignored user=%s stick_id=%r step=%r path=%r',
                       request.user.id, stick_id, step, request.path)
    return advanced


class AuthorizationContext:
    """
    The authorisation rule for one request, evaluated for a set of targets with a bounded number of queries.

    Mirrors `StickProtocol.is_authorized_for` (self; connection either way; common group; pending group invitation
    either way; both participants of the session named by `stick_id`; never when blocked by the target) and adds the
    one relation the protocol library does not model: a pending connection request either way, because the app
    fetches the other user's bundle right after sending a request and again while accepting one, before the
    connection row exists.

    Every relation query is filtered to the requested targets, so work scales with the targets, not with the
    caller's group graph. The caller's own session check runs at most once; the session check of a target that no
    other relation allows is the library's, one target at a time, which is the rare Party-only case.
    """

    def __init__(self, user, target_ids, stick_id=None):
        self.user = user
        self.stick_id = stick_id if isinstance(stick_id, str) and stick_id else None
        self.targets = {str(t) for t in target_ids} - {str(user.id)}
        self.allowed = set()
        self.blocked_by = set()
        self._caller_in_session = None
        self._members = None
        if not self.targets:
            return
        targets = self.targets
        ids = lambda qs, field='id': map(str, qs.values_list(field, flat=True))
        self.allowed.update(ids(user.connections.filter(id__in=targets)))
        self.allowed.update(ids(User.objects.filter(id__in=targets, connections=user)))
        self.allowed.update(ids(ConnectionRequest.objects.filter(from_user=user, to_user_id__in=targets), 'to_user_id'))
        self.allowed.update(ids(ConnectionRequest.objects.filter(to_user=user, from_user_id__in=targets), 'from_user_id'))
        my_groups = user.groups.values_list('id', flat=True)
        my_invited = user.invited_groups.values_list('id', flat=True)
        self.allowed.update(ids(User.objects.filter(id__in=targets, groups__in=my_groups).distinct()))
        self.allowed.update(ids(User.objects.filter(id__in=targets, invited_groups__in=my_groups).distinct()))
        self.allowed.update(ids(User.objects.filter(id__in=targets, groups__in=my_invited).distinct()))
        self.blocked_by.update(ids(user.blocked_by.filter(id__in=targets)))

    def caller_in_session(self):
        if self._caller_in_session is None:
            self._caller_in_session = stick_protocol.check_stick_id_authorization(self.user, self.stick_id)[0]
        return self._caller_in_session

    def member(self, member_id):
        if self._members is None:
            undecided = self.targets - self.allowed - self.blocked_by
            self._members = User.objects.in_bulk(undecided) if undecided else {}
        return self._members.get(member_id)

    def authorized(self, member_id):
        member_id = str(member_id)
        if member_id == str(self.user.id):
            return True
        if member_id in self.blocked_by:
            return False
        if member_id in self.allowed:
            return True
        if self.stick_id and self.caller_in_session():
            member = self.member(member_id)
            return member is not None and stick_protocol.check_stick_id_authorization(member, self.stick_id)[0]
        return False


def is_authorized_for(user, member_id, stick_id=None):
    """Single-target form of `AuthorizationContext`; the engine's authorisation rule for key material."""
    return AuthorizationContext(user, [member_id], stick_id).authorized(member_id)


def bundle_targets_denied(request, target_ids, stick_id=None):
    """
    Authorisation for PreKeyBundle fetches (audit S1, S3, S4). Returns the target ids the caller may not fetch.

    Logs every denial. Whether a denial is acted on is the view's decision, driven by settings.ENFORCE_BUNDLE_AUTH:
    off (shadow mode) serves the request unchanged, on refuses the denied targets.
    """
    context = AuthorizationContext(request.user, target_ids, stick_id)
    denied = [str(t) for t in target_ids if not context.authorized(t)]
    if denied:
        audit_log.warning('bundle auth %s user=%s targets=%r stick_id=%r path=%r',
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
        context = AuthorizationContext(user, connections_ids)
        for connection_id in connections_ids:
            if not context.authorized(connection_id):
                failed.append('connection:%s' % connection_id)
    party_id = data.get('party_id')
    if party_id and not stick_protocol.check_stick_id_authorization(user, str(party_id))[0]:
        failed.append('party:%s' % party_id)
    if failed:
        audit_log.warning('stick_id auth %s user=%s failed=%r path=%r',
                          'denied' if settings.ENFORCE_BUNDLE_AUTH else 'would deny',
                          user.id, failed, request.path)
    return failed
