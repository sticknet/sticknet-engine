from django.conf import settings
from django.db import transaction
from rest_framework import permissions, generics, status
from rest_framework.views import APIView
from rest_framework.response import Response
from knox.models import AuthToken

from sticknet.settings import TESTING
from users.models import User, Device, LimitedAccessToken
from groups.models import Group
from sticknet.permissions import LimitedAccessPermission
from users.serializers import UserSerializer
from stick_protocol.models import DecryptionSenderKey, PendingKey
from stick_protocol.stick_protocol import KeyIdConflict
from vault.models import File, VaultNote
from firebase_admin import auth
from keys.protocol import stick_protocol, audit_log, bundle_targets_denied, stick_id_request_denied
from keys.throttles import BundleThrottle
from keys import validation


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


def locked_user_if_session_alive(request):
    """
    Lock the caller's user row for the current transaction and confirm the request's token still exists.

    ChangePassword deletes the other devices' tokens while holding the same lock. A key upload that authenticated
    just before a password change therefore either runs first, in which case the password change sees the new keys
    and refuses an incomplete set, or waits for it and is refused here. Without this, keys encrypted under the old
    password could land after the change and make the next login fail. Returns None when the token is gone.
    """
    user = User.objects.select_for_update().get(pk=request.user.pk)
    token = getattr(request, 'auth', None)
    if token is None or not AuthToken.objects.filter(pk=token.pk).exists():
        return None
    return user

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
        stick_protocol.process_pre_key_bundle(request.data, user)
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
            stick_protocol.process_pre_keys(request.data, user)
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
        return Response({'sender_keys': response['sender_keys']})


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
        stick_protocol.process_sender_key(request.data, request.user)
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
        stick_protocol.process_sender_keys(request.data, request.user)
        return Response({"success": True})


class UploadStandardSenderKeys(APIView):
    """
    The following method is used to upload the SenderKeys of a standard session.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        validation.validate_standard_sender_keys_upload(request.data)
        stick_protocol.process_standard_sender_keys(request.data, request.user)
        return Response(status=status.HTTP_200_OK)


class UpdateActiveSPK(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with transaction.atomic():
            user = locked_user_if_session_alive(request)
            if user is None:
                return Response(status=status.HTTP_401_UNAUTHORIZED)
            validation.validate_signed_pre_key(request.data)
            try:
                stick_protocol.update_active_spk(request.data, user)
            except KeyIdConflict:
                return Response({'detail': 'key id already in use'}, status=status.HTTP_409_CONFLICT)
        return Response(status=status.HTTP_200_OK)


class UpdateActiveIK(APIView):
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
        return Response(status=status.HTTP_200_OK)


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
    `blocked`, `wrong_password` or `incomplete`.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with transaction.atomic():
            # The row lock serialises this with the key uploads (see locked_user_if_session_alive) and with the
            # other password checks of the account.
            user = User.objects.select_for_update().get(pk=request.user.pk)
            remaining = user.password_block_remaining()
            if remaining:
                return Response({'success': False, 'reason': 'blocked', 'block_time': remaining})
            result = stick_protocol.process_reencrypted_keys(request.data['keys'], user)
            if not result['success']:
                reason = result.get('reason')
                if reason == 'wrong_password':
                    user.record_password_failure()
                audit_log.warning('change-password refused user=%s reason=%s', user.id, reason)
                return Response({'success': False, 'reason': reason})
            vault_cipher = request.data['vault_cipher']
            for entry in vault_cipher['files_cipher']:
                file = File.objects.get(id=entry['id'], user=user)
                file.cipher = entry['cipher']
                if 'preview_cipher' in entry:
                    file.preview_cipher = entry['preview_cipher']
                file.save()
            for entry in vault_cipher['notes_cipher']:
                note = VaultNote.objects.get(id=entry['id'], user=user)
                note.cipher = entry['cipher']
                note.save()
            if 'profile_picture_cipher' in vault_cipher['profile']:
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
