"""
The engine's single StickProtocol instance and the request-level helpers built on it.

Kept apart from keys/views.py so that serializers and views in other apps can import it without pulling in the
views module (which itself imports serializers).
"""
import logging

from django.conf import settings
from knox.models import AuthToken
from stick_protocol.stick_protocol import StickProtocol

from users.models import User, Device
from groups.models import Group
from notifications.models import ConnectionRequest
from vault.models import File, VaultNote

SESSION_LIFE_CYCLE = 300

stick_protocol = StickProtocol(User, Device, Group, SESSION_LIFE_CYCLE, identity_mode=settings.IDENTITY_MODE)

# Decisions of the audit-remediation checks (chain step, bundle authorisation, throttle). In shadow mode this is the
# only visible effect of a check; read it before flipping ENFORCE_BUNDLE_AUTH / ENFORCE_BUNDLE_THROTTLE.
audit_log = logging.getLogger('sticknet.audit')


def locked_user_if_session_alive(request):
    """
    Lock the caller's user row for the current transaction and confirm the request's token still exists.

    ChangePassword deletes the other devices' tokens while holding the same lock. A write of password-protected
    material (a key upload, a Vault file or note, a profile picture) that authenticated just before a password
    change therefore either runs first, in which case the password change sees the new row and refuses an
    incomplete set, or waits for it and is refused here. Without this, material encrypted under the old password
    could land after the change and be unreadable for good. Returns None when the token is gone.
    """
    user = User.objects.select_for_update().get(pk=request.user.pk)
    token = getattr(request, 'auth', None)
    if token is None or not AuthToken.objects.filter(pk=token.pk).exists():
        return None
    return user


def vault_reencryption_gaps(user, vault_cipher):
    """
    What a password change's `vault_cipher` fails to cover, as a list of `kind:id` strings; empty when complete.

    The rule is the one the server library applies to the keys: every live row encrypted under the password must
    be re-encrypted in the same request, or the change is refused, because a row left behind is unreadable under
    the new password. Files and notes the client names that no longer exist are not gaps (nothing left to
    re-encrypt); a file whose stored cipher is empty needs none; a stored preview needs its re-encrypted preview;
    a note always has a cipher; the profile picture's own-view cipher counts when one is stored. An id listed
    twice is ambiguous and a gap. To be called under the user's row lock, which the Vault writers take as well.
    """
    gaps = []

    def index(entries, kind):
        seen = {}
        for entry in entries:
            key = str(entry['id'])
            if key in seen:
                gaps.append('%s:%s:duplicate' % (kind, key))
            seen[key] = entry
        return seen

    files = index(vault_cipher['files_cipher'], 'file')
    for file_id, cipher, preview in File.objects.filter(user=user, is_folder=False).values_list('id', 'cipher', 'preview_cipher'):
        entry = files.get(str(file_id))
        if cipher and (entry is None or entry.get('cipher') is None):
            gaps.append('file:%s' % file_id)
        if preview and (entry is None or entry.get('preview_cipher') is None):
            gaps.append('file:%s:preview' % file_id)
    notes = index(vault_cipher['notes_cipher'], 'note')
    for note_id in VaultNote.objects.filter(user=user).values_list('id', flat=True):
        entry = notes.get(str(note_id))
        if entry is None or entry.get('cipher') is None:
            gaps.append('note:%s' % note_id)
    picture = user.profile_picture
    if picture is not None and picture.self_cipher and vault_cipher['profile'].get('profile_picture_cipher') is None:
        gaps.append('profile_picture')
    return gaps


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
    The authorisation rule for one request, evaluated for a set of targets.

    The protocol library decides (`StickProtocol.is_authorized_for_many`: self; connection either way; common group;
    pending group invitation either way; both participants of the session named by `stick_id`; never when blocked by
    the target). The engine adds the one relation the library does not model: a pending connection request either
    way, because the app fetches the other user's bundle right after sending a request and again while accepting
    one, before the connection row exists. A target that blocked the caller is refused even with a pending request.
    """

    def __init__(self, user, target_ids, stick_id=None):
        self.user = user
        targets = {str(t) for t in target_ids}
        stick_id = stick_id if isinstance(stick_id, str) and stick_id else None
        self.allowed = stick_protocol.is_authorized_for_many(user, targets, stick_id)
        pending = targets - self.allowed - {str(user.id)}
        if pending:
            blocked_by = set(map(str, user.blocked_by.filter(id__in=pending).values_list('id', flat=True)))
            pending -= blocked_by
        if pending:
            requested = ConnectionRequest.objects.filter(from_user=user, to_user_id__in=pending).values_list('to_user_id', flat=True)
            requesting = ConnectionRequest.objects.filter(to_user=user, from_user_id__in=pending).values_list('from_user_id', flat=True)
            self.allowed |= set(map(str, requested)) | set(map(str, requesting))

    def authorized(self, member_id):
        member_id = str(member_id)
        return member_id == str(self.user.id) or member_id in self.allowed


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
