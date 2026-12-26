from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from rest_framework import permissions, generics, status
from rest_framework.views import APIView
from rest_framework.response import Response
from knox.models import AuthToken

from sticknet.settings import TESTING
from users.models import User, Device, LimitedAccessToken, NotAnAttempt
from groups.models import Group
from sticknet.permissions import LimitedAccessPermission
from users.serializers import UserSerializer
from stick_protocol.models import DecryptionSenderKey, PendingKey, IdentityKey, SignedPreKey, PreKey
from stick_protocol.stick_protocol import KeyIdConflict, InvalidKeyCipher, InvalidSenderKeyUpload, InvalidIdentityKeyChain
from vault.models import File, VaultNote
from firebase_admin import auth
from keys.protocol import stick_protocol, audit_log, bundle_targets_denied, stick_id_request_denied, \
    locked_user_if_session_alive, vault_reencryption_gaps
from keys.throttles import BundleThrottle
from keys import validation


# What the server library refuses about a request after the shape checks passed: key material in no known backup
# format, a standard sender key that does not name its recipient's identity key consistently, an identity key chained
# wrongly, or a row the request names that does not exist (a sticky sender key naming an identity key the recipient
# never had). All of them are the client's error: answered 400, nothing stored.
LIBRARY_CLIENT_ERRORS = (InvalidKeyCipher, InvalidSenderKeyUpload, InvalidIdentityKeyChain, ObjectDoesNotExist)


def library_refused(error):
    audit_log.warning('library refused %s: %s', type(error).__name__, error)
    return Response({'detail': str(error) or type(error).__name__}, status=status.HTTP_400_BAD_REQUEST)


def parse_bool(value, default=True):
    """Query-string booleans arrive as strings; absent means `default`."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes')


def find_user_for_login(data):
    if data.get('ethereum_address') is not None:
        auth_id = data['ethereum_address']
        return auth_id, User.objects.get(ethereum_address=auth_id)
    if data.get('phone') is not None:
        auth_id = data['phone']
        return auth_id, User.objects.get(phone=auth_id)
    auth_id = data['email'].lower()
    return auth_id, User.objects.get(email=auth_id)


class UploadPreKeyBundle(APIView):
    permission_classes = [LimitedAccessPermission]

    def post(self, request):
        validation.object_body(request.data)
        if 'ethereum_address' in request.data and request.data['ethereum_address'] != None:
            auth_id = request.data['ethereum_address']
            user = User.objects.get(ethereum_address=auth_id)
        elif 'phone' in request.data and request.data['phone'] != None:
            auth_id = request.data['phone']
            user = User.objects.get(phone=auth_id)
        else:
            auth_id = request.data['email'].lower()
            user = User.objects.get(email=auth_id)
        validation.validate_pre_key_bundle_upload(request.data)
        try:
            stick_protocol.process_pre_key_bundle(request.data, user)
        except LIBRARY_CLIENT_ERRORS as error:
            return library_refused(error)
        LimitedAccessToken.objects.get(auth_id=auth_id).delete()
        party = user.parties.get(individual=False)
        self_party = user.parties.get(individual=True)
        auth_token = AuthToken.objects.create(user)
        device = Device.objects.get(user=user)
        device.auth_token = auth_token[0]
        device.save()
        firebase_token = auth.create_custom_token(user.id, {'email': user.email}) if not TESTING else 'firebase_token'
        return Response({'party_id': party.id, 'self_party_id': self_party.id, "token": auth_token[1], 'firebase_token': firebase_token})


class UploadPreKeys(APIView):
    """
    A user would need to refill their PreKeys on the server every while whenever it goes below a certain N value.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with transaction.atomic():
            user = locked_user_if_session_alive(request)
            if user is None:
                return Response(status=status.HTTP_401_UNAUTHORIZED)
            validation.validate_pre_keys_upload(request.data)
            try:
                stick_protocol.process_pre_keys(request.data, user)
            except LIBRARY_CLIENT_ERRORS as error:
                return library_refused(error)
        return Response(status=status.HTTP_200_OK)


class FetchPreKeyBundle(APIView):
    """
    Fetch the PreKeyBundle of one user to create a pairwise session.

    Query parameters: `id` (the target user), optional `is_sticky` / `isSticky` (accepted in both spellings; the
    handlers send the camel-cased one, which the request wrapper does not convert), optional `stick_id` / `stickId`
    naming the session the bundle is for. The sticky flag no longer decides whether the target's PreKey is kept:
    every PreKey handed out is marked used, retention is the server's decision (server library 1.3.0).

    Authorisation (audit S1): the caller must be allowed to start a session with the target, see
    `StickProtocol.is_authorized_for`. Until ENFORCE_BUNDLE_AUTH is on the check only logs. Metering (S4) through
    `BundleThrottle`, likewise shadow-first.
    """
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [BundleThrottle]
    throttle_scope = 'bundle'

    def get(self, request):
        user_id = request.GET.get("id")
        is_sticky = parse_bool(request.GET.get('is_sticky', request.GET.get('isSticky')))
        stick_id = request.GET.get('stick_id', request.GET.get('stickId'))
        if bundle_targets_denied(request, [user_id], stick_id) and settings.ENFORCE_BUNDLE_AUTH:
            return Response(status=status.HTTP_403_FORBIDDEN)
        data = {'user_id': user_id, 'is_sticky': is_sticky}
        PKB = stick_protocol.get_pre_key_bundle(data)
        return Response(PKB)


class FetchPreKeyBundles(APIView):
    """
    Similar to the above method, but fetches PreKeyBundles of several users at once. This method allows a user to
    communicate their SenderKey to multiple members of a party at once.
    """
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [BundleThrottle]
    throttle_scope = 'bundle'

    def post(self, request):
        # You can either provide in the request a list of `users_id` or just a `group_id`.
        stick_id = validation.object_body(request.data).get('stick_id')
        if "users_id" in request.data:
            # One PreKey is consumed per list entry while the response is keyed by user, so a repeated id would
            # drain that user's pool in a single, singly-throttled request.
            users_id = list(dict.fromkeys(validation.id_list_field(request.data, 'users_id')))
        else:
            group_id = request.data["group_id"]
            member = (request.user.groups.filter(id=group_id).exists()
                      or request.user.invited_groups.filter(id=group_id).exists())
            if not member:
                audit_log.warning('bundle auth %s user=%s group=%r path=%r',
                                  'denied' if settings.ENFORCE_BUNDLE_AUTH else 'would deny',
                                  request.user.id, group_id, request.path)
                if settings.ENFORCE_BUNDLE_AUTH:
                    return Response(status=status.HTTP_403_FORBIDDEN)
            users_id = Group.objects.get(id=group_id).get_all_users_ids()
        denied = bundle_targets_denied(request, users_id, stick_id)
        if denied and settings.ENFORCE_BUNDLE_AUTH:
            # Serve the allowed targets; the handlers already cope with ids the server drops from the list.
            users_id = [user_id for user_id in users_id if str(user_id) not in denied]
            if not users_id:
                return Response(status=status.HTTP_403_FORBIDDEN)
        response = stick_protocol.get_pre_key_bundles(request.user, users_id)
        return Response(response)


class FetchSenderKey(APIView):
    """
    The following method is used to fetch the SenderKey of a stickySession.
    The body should contain the following fields:
        * stick_id - String
        * member_id - String
        * is_sticky - Boolean (are you fetching the SenderKey of a Sticky session or a standard session)
        * is_invitation - Boolean
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        response = stick_protocol.get_sender_key(request.data, request.user)
        if 'authorized' in response and not response['authorized']:
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        if not 'party_exists' in response or not response['party_exists']:
            return Response({'party_exists': False})
        return Response(
            {'sender_key': response['sender_key'], 'party_exists': response['party_exists']})


class FetchStandardSenderKeys(APIView):
    """
    The following method is used to fetch the standard session sender keys of a group.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        group_id = request.data['group_id']
        group = Group.objects.get(id=group_id)
        response = stick_protocol.get_standard_sender_keys(request.data, request.user, group)
        if not response['authorized']:
            return Response(status=status.HTTP_401_UNAUTHORIZED)
        # `identity_key_ids` (server library 1.4.0): per one-time id, the recipient's identity key the sender sealed
        # the key to, or null when the uploader did not say. Clients on 1.3.0 read `sender_keys` only.
        return Response({'sender_keys': response['sender_keys'], 'identity_key_ids': response['identity_key_ids']})


class FetchUploadedSenderKeys(APIView):
    """
    Before a user makes an upload they need to know which stick_id to use (whether the current sticky session has expired).
    Also, they need to know which members of the target party does not have their SenderKey for that sticky session.
    This following method expects these arguments in the request body:
    * groups_ids - a list of groups ids
    * connections_ids - a list of users ids
    * is_sticky - boolean, indicates whether the user is intending to use a sticky session
    * isProfile - boolean, indicates whether the user is sharing to their profile (includes all their connections)
    * party_id (optional) - boolean, the party_id of a user
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        # Audit S3: the caller must belong to every group and be allowed to reach every connection they name.
        if stick_id_request_denied(request) and settings.ENFORCE_BUNDLE_AUTH:
            return Response(status=status.HTTP_403_FORBIDDEN)
        response = stick_protocol.get_stick_id(request.data, request.user)
        return Response(response)


class GetActiveStickId(APIView):
    """
    The following method gets the active sticky session stick_id associated with a particular party_id that already exists.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.string_field(request.data, 'party_id', 100)
        response = stick_protocol.get_active_stick_id(request.data, request.user)
        if not response.get('exists', True):
            # No sticky session for this party yet (server library 1.3.1, audit S10): the client creates one first.
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(response)


class UploadSenderKey(APIView):
    """
    The following method is used to upload a SenderKey of a sticky session for a user. Typically used when a user
    receives a `PendingKey` request.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.validate_sender_key_upload(request.data)
        try:
            stick_protocol.process_sender_key(request.data, request.user)
        except LIBRARY_CLIENT_ERRORS as error:
            return library_refused(error)
        return Response(status=status.HTTP_200_OK)


class UploadSenderKeys(APIView):
    """
    The following method is used to upload SenderKeys of multiple users at once. Before making an upload, and after
    the user has made a request to get the UploadedSenderKeys, and now knows which users does not have SenderKeys for
    a particular sticky session, the user can upload those SenderKeys through this method.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.validate_sender_keys_upload(request.data, uploader_id=request.user.id)
        try:
            stick_protocol.process_sender_keys(request.data, request.user)
        except LIBRARY_CLIENT_ERRORS as error:
            return library_refused(error)
        return Response({"success": True})


class UploadStandardSenderKeys(APIView):
    """
    The following method is used to upload the SenderKeys of a standard session.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.validate_standard_sender_keys_upload(request.data)
        try:
            stick_protocol.process_standard_sender_keys(request.data, request.user)
        except LIBRARY_CLIENT_ERRORS as error:
            return library_refused(error)
        return Response(status=status.HTTP_200_OK)


class UpdateActiveSPK(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with transaction.atomic():
            user = locked_user_if_session_alive(request)
            if user is None:
                return Response(status=status.HTTP_401_UNAUTHORIZED)
            validation.validate_signed_pre_key(request.data, 'body')
            try:
                stick_protocol.update_active_spk(request.data, user)
            except KeyIdConflict:
                return Response({'detail': 'key id already in use'}, status=status.HTTP_409_CONFLICT)
            except LIBRARY_CLIENT_ERRORS as error:
                return library_refused(error)
        return Response(status=status.HTTP_200_OK)


class UpdateActiveIK(APIView):
    """
    Rotate the identity key. Since server library 1.4.0 the upload may embed `signed_pre_key`, activated together
    with the identity key in one transaction, and chain the new key to the one it replaces with `prev_key_id` and
    `signature` (IDENTITY_CHAIN.md). A bare upload, as the current app sends it, behaves as before. 409 when the key
    id is already taken by other material, 400 when the chain or the key material is malformed.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with transaction.atomic():
            user = locked_user_if_session_alive(request)
            if user is None:
                return Response(status=status.HTTP_401_UNAUTHORIZED)
            validation.validate_identity_key(request.data)
            try:
                stick_protocol.update_active_ik(request.data, user)
            except KeyIdConflict:
                return Response({'detail': 'key id already in use'}, status=status.HTTP_409_CONFLICT)
            except LIBRARY_CLIENT_ERRORS as error:
                return library_refused(error)
        return Response(status=status.HTTP_200_OK)


class FetchIdentityKeyChain(APIView):
    """
    The identity key chain of a user (server library 1.4.0, IDENTITY_CHAIN.md), for a receiver that meets a key it
    has not seen and wants to check that it descends from the key it trusts. Query parameters: `id` (the user),
    optional `key_id` (the chain ends at that key instead of the active one).

    Authorisation is the bundle rule (`bundle_targets_denied`), shadow-first like the bundle fetches, with the
    same optional `stick_id` / `stickId`: two participants of a session who are neither connected nor in a common
    group may fetch each other's bundle for that session, and must be able to fetch the chain for it as well. The
    keys are public; the rule only keeps strangers from mapping who rotated when.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user_id, key_id, stick_id = validation.validate_identity_key_chain_request(request.GET)
        if bundle_targets_denied(request, [user_id], stick_id) and settings.ENFORCE_BUNDLE_AUTH:
            return Response(status=status.HTTP_403_FORBIDDEN)
        data = {'user_id': user_id}
        if key_id is not None:
            data['key_id'] = key_id
        result = stick_protocol.fetch_identity_key_chain(data)
        if not result.get('exists', True):
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(result)


class FetchKeyBundle(APIView):
    """
    The caller's own stored key ciphers (`identity_keys`, `signed_pre_keys`, `pre_keys`, each row `id`, `public`,
    `cipher`, `salt`), against the current password hash. A password change must re-encrypt every key the server
    holds, not the keys this device has (another device may have added some since this one logged in), so the
    client fetches the full set here first (server library 1.4.0, `process_reencrypted_keys`). Nothing of login's
    side effects: no sender keys or DSKs, and the device's one-time id is not renewed.

    Runs under the account's password lockout, like login and verify-password, and keeps verify-password's shape:
    `{'verified': True, 'bundle': ...}` or `{'verified': False, 'blocked', 'block_time'}`.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.validate_key_bundle_request(request.data)

        def verify(locked_user):
            if not locked_user.check_password(request.data['password_hash']):
                return None
            rows = lambda model: [{'id': key.key_id, 'public': key.public, 'cipher': key.cipher, 'salt': key.salt}
                                  for key in model.objects.filter(user=locked_user).order_by('key_id')]
            return {'identity_keys': rows(IdentityKey), 'signed_pre_keys': rows(SignedPreKey), 'pre_keys': rows(PreKey)}

        outcome, block_time, bundle = request.user.password_attempt(verify)
        if outcome == 'blocked':
            return Response({'verified': False, 'blocked': True, 'block_time': block_time})
        if outcome == 'failed':
            audit_log.warning('fetch-key-bundle refused user=%s reason=wrong_password', request.user.id)
            return Response({'verified': False, 'blocked': block_time > 0, 'block_time': block_time})
        return Response({'verified': True, 'bundle': bundle})


class UpgradeKeyCiphers(APIView):
    """
    Move the account's stored private-key ciphers to backup format v2 (server library 1.4.0, KEY_BACKUP.md): the
    client logged in, found v1 rows, derived the account's backup key, re-encrypted the full set the login
    returned and submits it with the login password hash. The password, its salt and the other devices' sessions
    are untouched; this is not a password change.

    Runs under the account's password lockout: a wrong password counts like a failed login, and a blocked account
    is refused before the library is called. The library refuses `wrong_format` and `salt_mismatch` before it
    looks at the password, so those neither count nor clear the counter; `incomplete` is decided after the
    password was proven and clears it like any right password. Keeps the `success` / `reason` shape of
    change-password.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.validate_upgrade_key_ciphers(request.data)

        def verify(locked_user):
            result = stick_protocol.upgrade_key_ciphers(request.data, locked_user)
            if result['success'] or result['reason'] == 'incomplete':
                return result  # the password was right
            if result['reason'] == 'wrong_password':
                return None
            return NotAnAttempt(result)  # refused on shape, before the password was looked at

        outcome, block_time, result = request.user.password_attempt(verify)
        if outcome == 'blocked':
            return Response({'success': False, 'reason': 'blocked', 'block_time': block_time})
        if outcome == 'failed':
            audit_log.warning('upgrade-key-ciphers refused user=%s reason=wrong_password', request.user.id)
            return Response({'success': False, 'reason': 'wrong_password', 'block_time': block_time})
        if not result['success']:
            audit_log.warning('upgrade-key-ciphers refused user=%s reason=%s', request.user.id, result['reason'])
        return Response(result)


class Login(generics.GenericAPIView):
    """
    This Login method should be called after the user have verified their email/ethereum_address and got their LimitedAccessToken.
    As a 2FA mechanism, the user need to provide their password. If the password is correct, return to the user their keys:
        * Identity Key
        * Signed Pre Key
        * Pre Keys
        * Encrypting Sender Keys
    On the client-side, the password will be used to decrypt the private keys of the IdentityKey, SignedPreKey
    and PreKeys (using a secret key derived from the password through Argon2).
    The user will be able to re-establish their pairwise signal sessions. After that, the user can decrypt their ESKs
    as well as any of the DSKs the was sent to them, which they can fetch again from the server as needed.
    """
    permission_classes = [LimitedAccessPermission]

    def post(self, request):
        auth_id, user = find_user_for_login(request.data)

        def verify(locked_user):
            result = stick_protocol.verify_password_and_get_keys(request.data, locked_user)
            return result if result['verify'] else None

        outcome, block_time, response = user.password_attempt(verify)
        if outcome == 'blocked':
            return Response({"correct": False, "blocked": True, "block_time": block_time})
        if outcome == 'ok':
            user.is_active = True
            user.save(update_fields=['is_active'])
            DSKs = []
            DSKs_ids = []
            for group in user.groups.all():
                if group.display_name.user.id != user.id:
                    dsk = DecryptionSenderKey.objects.filter(stick_id=group.display_name.stick_id,
                                                             of_user=group.display_name.user, for_user=user).first()
                    if dsk:
                        DSKs.append(
                            {'key': dsk.key, 'identity_key_id': dsk.identity_key.key_id, 'pre_key_id': dsk.pre_key.key_id if dsk.pre_key_id else None,
                             'sender_id': group.display_name.user.id, 'stick_id': group.display_name.stick_id})
                        DSKs_ids.append(dsk.id)
                if group.cover and group.cover.user.id != user.id:
                    dsk = DecryptionSenderKey.objects.filter(stick_id=group.cover.stick_id,
                                                             of_user=group.cover.user, for_user=user).first()
                    if dsk:
                        DSKs.append(
                            {'key': dsk.key, 'identity_key_id': dsk.identity_key.key_id, 'pre_key_id': dsk.pre_key.key_id if dsk.pre_key_id else None,
                             'sender_id': group.cover.user.id, 'stick_id': group.cover.stick_id})
                        DSKs_ids.append(dsk.id)
            response['bundle']['DSKs'] = DSKs
            LimitedAccessToken.objects.get(auth_id=auth_id).delete()
            devices_count = user.devices.all().count()
            auth_token = AuthToken.objects.create(user)
            device = Device.objects.get(user=user, device_id=request.data['device_id'])
            if device.auth_token:
                device.auth_token.delete()
            device.auth_token = auth_token[0]
            device.save()
            firebase_token = auth.create_custom_token(user.id, {'email': user.get_firebase_email()}) if not TESTING else 'firebase_token'
            return Response({
                "user": UserSerializer(user, context=self.get_serializer_context()).data,
                "token": auth_token[1],
                "firebase_token": firebase_token,
                "bundle": response['bundle'],
                "correct": True,
                "devices_count": devices_count,
                "chat_backup_timestamp": 0
            })
        return Response({"correct": False, "blocked": block_time > 0, 'block_time': settings.PASSWORD_BLOCK_MINUTES})


class WebLogin(generics.GenericAPIView):
    permission_classes = [LimitedAccessPermission]

    def post(self, request):
        auth_id, user = find_user_for_login(request.data)
        outcome, block_time, _ = user.password_attempt(lambda u: u.check_password(request.data['password_hash']))
        if outcome == 'blocked':
            return Response({"correct": False, "blocked": True, "block_time": block_time})
        if outcome == 'ok':
            user.is_active = True
            user.save(update_fields=['is_active'])
            LimitedAccessToken.objects.get(auth_id=auth_id).delete()
            auth_token = AuthToken.objects.create(user)
            return Response({
                "user": UserSerializer(user, context=self.get_serializer_context()).data,
                "token": auth_token[1],
                "correct": True,
                "web_key": user.web_key
            })
        return Response({"correct": False, "blocked": block_time > 0, 'block_time': settings.PASSWORD_BLOCK_MINUTES})



class FetchOneTimeId(APIView):
    """
    The following method is used to fetch the OneTimeId of a user.
    An example of usage is when entering a chat room a user need to know
    the current one_time_id of the recipient.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        id = request.GET.get("id")
        user = User.objects.get(id=id)
        is_blocked = request.user in user.blocked.all()
        return Response({'one_time_id': user.one_time_id, 'name': user.name, 'is_blocked': is_blocked})


class ChangePassword(APIView):
    """
    Change the account password: the keys re-encrypted under the new password, the re-encrypted Vault ciphers and
    the new password hash arrive together.

    Order matters. The library checks the current password and the completeness of the key set first and writes
    nothing on failure; only then are the Vault ciphers written and the other devices logged out, all in one
    transaction. The former order wrote the Vault ciphers before the password was checked, and accepted a key set
    that left keys under the old password, which made the next login fail for every device.

    Failure keeps the 200 / `success: false` shape the current app renders, with a `reason` the new app can show:
    `blocked`, `wrong_password`, `incomplete`, `wrong_format` (a cipher in no known backup format, mixed formats,
    or a salt that is not 32 bytes) or `salt_mismatch` (a v2 set with more than one backup salt). The payload's
    shape is checked first (400); the keys may be in backup format v1 or v2, all in one (server library 1.4.0).

    The Vault ciphers follow the same completeness rule as the keys (`vault_reencryption_gaps`): every live file
    cipher, preview cipher, note and the profile picture's own-view cipher must be re-encrypted in the request, or
    the change is refused as `incomplete` with the gaps named in `detail`, before the library is called. A row the
    client names that no longer exists is skipped: there is nothing left to re-encrypt. The Vault writers take the
    same row lock and check their token (`locked_user_if_session_alive`), so a write encrypted under the old
    password cannot land between this check and the commit.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.validate_change_password(request.data)
        with transaction.atomic():
            # The row lock serialises this with the key uploads (see locked_user_if_session_alive) and with the
            # other password checks of the account.
            user = User.objects.select_for_update().get(pk=request.user.pk)
            remaining = user.password_block_remaining()
            if remaining:
                return Response({'success': False, 'reason': 'blocked', 'block_time': remaining})
            gaps = vault_reencryption_gaps(user, request.data['vault_cipher'])
            if gaps:
                audit_log.warning('change-password refused user=%s reason=incomplete vault=%r', user.id, gaps[:20])
                return Response({'success': False, 'reason': 'incomplete', 'detail': gaps[:20]})
            result = stick_protocol.process_reencrypted_keys(request.data['keys'], user)
            if not result['success']:
                reason = result.get('reason')
                if reason == 'wrong_password':
                    user.record_password_failure()
                audit_log.warning('change-password refused user=%s reason=%s', user.id, reason)
                return Response({'success': False, 'reason': reason})
            vault_cipher = request.data['vault_cipher']
            for entry in vault_cipher['files_cipher']:
                file = File.objects.filter(id=entry['id'], user=user).first()
                if file is None:
                    audit_log.info('change-password: file %r of user %s is gone, skipped', entry['id'], user.id)
                    continue
                # A null cipher is a file whose column was empty when the app fetched it: nothing to replace.
                if entry.get('cipher') is not None:
                    file.cipher = entry['cipher']
                if entry.get('preview_cipher') is not None:
                    file.preview_cipher = entry['preview_cipher']
                file.save(update_fields=['cipher', 'preview_cipher'])
            for entry in vault_cipher['notes_cipher']:
                note = VaultNote.objects.filter(id=entry['id'], user=user).first()
                if note is None:
                    audit_log.info('change-password: note %r of user %s is gone, skipped', entry['id'], user.id)
                    continue
                if entry.get('cipher') is not None:
                    note.cipher = entry['cipher']
                note.save(update_fields=['cipher'])
            if vault_cipher['profile'].get('profile_picture_cipher') is not None:
                user.profile_picture.self_cipher = vault_cipher['profile']['profile_picture_cipher']
                user.profile_picture.save()
            device = Device.objects.get(device_id=request.data['device_id'], user=user)
            for token in AuthToken.objects.filter(user=user):
                if token.token_key != device.auth_token.token_key:
                    token.delete()
            user.record_password_success()
        return Response({'success': True})


class FetchPendingKeys(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        pending_keys = PendingKey.objects.filter(owner=request.user)
        pending_keys_list = []
        for key in pending_keys:
            pending_keys_list.append({'stick_id': key.stick_id, 'sender_id': key.owner.id, 'receiver_id': key.user.id})
        pending_keys.all().delete()
        return Response({'pending_keys': pending_keys_list})
