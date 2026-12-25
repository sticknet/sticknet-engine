"""
Access controls on the key endpoints and the account: the monotonic chain step, who may fetch whose PreKey bundles,
the session-membership authorisation rule, key uploads after a password change, password lockouts and the
ChangePassword flow. Each test replays the request the client handlers actually send (snake-cased bodies,
camel-cased query strings) and checks the negative or adversarial case the protection exists for.
"""
import base64
import datetime
import secrets

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.test import override_settings
from django.utils import timezone
from knox.crypto import create_token_string, hash_token
from knox.models import AuthToken
from rest_framework.test import APITestCase, APIRequestFactory, force_authenticate

from groups.models import Group
from keys.views import UploadPreKeys
from keys.protocol import stick_protocol, is_authorized_for
from keys.throttles import BundleThrottle
from notifications.models import ConnectionRequest
from stick_protocol.models import EncryptionSenderKey, IdentityKey, SignedPreKey, PreKey, Party
from users.models import User, Device, LimitedAccessToken
from vault.models import VaultNote

# The client sends an Argon2 hash of the password; the server only compares it. Any string works as a fixture.
TEST_PASSWORD_HASH = 'test-fixture-not-a-real-credential'
NEW_SALT = base64.b64encode(b'fixture-salt-after-the-change-32').decode()   # 32 bytes, as the clients send it
NEW_CIPHER = base64.b64encode(bytes([0x6e]) * 64).decode()                     # a well-formed v1 cipher
NEW_KEY_SALT = base64.b64encode(bytes([0x6f]) * 32).decode()
PARTY_ID = '5a71cdda-77d0-40ab-b232-289888062562'
STICK_ID = PARTY_ID + '0'


def make_user(uid, **extra):
    user = User.objects.create(id=uid, username=uid, finished_registration=True, **extra)
    IdentityKey.objects.create(key_id=1, public='ik', cipher='c', user=user, salt='s', active=True, timestamp=1)
    SignedPreKey.objects.create(key_id=1, public='spk', signature='g', cipher='c', user=user, salt='s', active=True,
                                timestamp=1)
    PreKey.objects.create(key_id=1, public='pk', cipher='c', user=user, salt='s')
    PreKey.objects.create(key_id=2, public='pk', cipher='c', user=user, salt='s')
    return user


def login_as(test, user):
    test.auth_token = AuthToken.objects.create(user)
    test.client.credentials(HTTP_AUTHORIZATION='Token ' + test.auth_token[1])


def limited_access(test, auth_id):
    LimitedAccessToken.objects.filter(auth_id=auth_id).delete()      # a failed login leaves the token in place
    token = create_token_string()
    LimitedAccessToken.objects.create(hash=hash_token(token), salt=secrets.token_hex(8), auth_id=auth_id)
    test.client.credentials(HTTP_AUTHORIZATION=token)


class TestChainStep(APITestCase):
    def setUp(self):
        self.user = make_user('me')
        login_as(self, self.user)
        self.esk = EncryptionSenderKey.objects.create(user=self.user, key_id=7, party_id=PARTY_ID, chain_id=0,
                                                      identity_key=IdentityKey.objects.get(user=self.user), key='k', step=10)

    def post_step(self, step):
        body = {'stick_id': STICK_ID, 'chain_step': step, 'text': 't', 'uri': 'u', 'file_size': 1, 'text_length': 1}
        return self.client.post('/api/upload-categories/', body)

    def stored(self):
        return EncryptionSenderKey.objects.get(pk=self.esk.pk).step

    def test_step_only_moves_forward(self):
        self.assertEqual(self.post_step(12).status_code, 200)
        self.assertEqual(self.stored(), 12)
        self.assertEqual(self.post_step(5).status_code, 200)       # stale device: accepted, step not rewound
        self.assertEqual(self.stored(), 12)
        self.assertEqual(self.post_step(12).status_code, 200)
        self.assertEqual(self.stored(), 12)

    def test_malformed_and_far_ahead_steps_are_ignored_not_errors(self):
        for bad in ('abc', -1, 1.5, True, 12 + 301, None):
            response = self.post_step(bad)
            self.assertEqual(response.status_code, 200, repr(bad))
            self.assertEqual(self.stored(), 10, repr(bad))

    def test_missing_session_is_not_a_server_error(self):
        body = {'stick_id': 'x' * 36 + '0', 'chain_step': 3, 'text': 't', 'uri': 'u', 'file_size': 1, 'text_length': 1}
        self.assertEqual(self.client.post('/api/upload-categories/', body).status_code, 200)


class TestBundleFetches(APITestCase):
    def setUp(self):
        cache.clear()
        self.me = make_user('me')
        self.friend = make_user('friend')
        self.stranger = make_user('stranger')
        self.me.connections.add(self.friend)
        login_as(self, self.me)

    def test_sticky_flag_is_read_in_both_spellings_and_never_deletes(self):
        PreKey.objects.create(key_id=3, public='pk', cipher='c', user=self.friend, salt='s')
        for query in ('?id=friend&isSticky=false', '?id=friend&is_sticky=false', '?id=friend'):
            before = PreKey.objects.filter(user=self.friend).count()
            response = self.client.get('/api/fetch-pkb/' + query)
            self.assertEqual(response.status_code, 200, query)
            self.assertIn('pre_key_id', response.data, query)
            self.assertEqual(PreKey.objects.filter(user=self.friend).count(), before, query)
        self.assertEqual(PreKey.objects.filter(user=self.friend, used=True).count(), 3)
        self.assertEqual(PreKey.objects.filter(user=self.friend, used=True, used_at__isnull=False).count(), 3)
        # Pool exhausted: a bundle without a PreKey, not an error.
        response = self.client.get('/api/fetch-pkb/?id=friend&isSticky=false')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('pre_key_id', response.data)

    def test_shadow_mode_logs_but_serves(self):
        with self.assertLogs('sticknet.audit', level='WARNING') as logs:
            response = self.client.get('/api/fetch-pkb/?id=stranger&isSticky=false')
        self.assertEqual(response.status_code, 200)
        self.assertIn('pre_key_id', response.data)
        self.assertTrue(any('would deny' in line and 'stranger' in line for line in logs.output))

    @override_settings(ENFORCE_BUNDLE_AUTH=True)
    def test_enforcing_refuses_stranger_and_keeps_connection(self):
        self.assertEqual(self.client.get('/api/fetch-pkb/?id=stranger').status_code, 403)
        self.assertEqual(PreKey.objects.filter(user=self.stranger, used=True).count(), 0)
        self.assertEqual(self.client.get('/api/fetch-pkb/?id=friend').status_code, 200)
        self.assertEqual(self.client.get('/api/fetch-pkb/?id=me').status_code, 200)

    @override_settings(ENFORCE_BUNDLE_AUTH=True)
    def test_enforcing_party_session_allows_party_only_members(self):
        # Two connections of a profile owner share nothing but the owner's party.
        owner = make_user('owner')
        owner.connections.add(self.me, self.stranger)
        party = Party.objects.create(user=owner)
        self.assertEqual(self.client.get('/api/fetch-pkb/?id=stranger').status_code, 403)
        self.assertEqual(self.client.get('/api/fetch-pkb/?id=stranger&stickId=%s0' % party.id).status_code, 200)

    @override_settings(ENFORCE_BUNDLE_AUTH=True)
    def test_enforcing_bundles_drops_denied_targets(self):
        response = self.client.post('/api/fetch-pkbs/', {'users_id': ['me', 'friend', 'stranger']})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data['bundles']), {'me', 'friend'})
        self.assertEqual(self.client.post('/api/fetch-pkbs/', {'users_id': ['stranger']}).status_code, 403)
        group = Group.objects.create(id='g1')
        self.stranger.groups.add(group)
        self.assertEqual(self.client.post('/api/fetch-pkbs/', {'group_id': 'g1'}).status_code, 403)
        self.me.groups.add(group)
        self.assertEqual(self.client.post('/api/fetch-pkbs/', {'group_id': 'g1'}).status_code, 200)

    def test_repeated_target_consumes_one_prekey(self):
        response = self.client.post('/api/fetch-pkbs/', {'users_id': ['friend', 'friend', 'friend']})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['users_id'], ['friend'])
        self.assertEqual(PreKey.objects.filter(user=self.friend, used=True).count(), 1)

    def test_bundles_shadow_mode_serves_everything(self):
        with self.assertLogs('sticknet.audit', level='WARNING'):
            response = self.client.post('/api/fetch-pkbs/', {'users_id': ['friend', 'stranger']})
        self.assertEqual(set(response.data['bundles']), {'friend', 'stranger'})

    def test_stick_id_request_membership(self):
        group = Group.objects.create(id='g1')
        self.stranger.groups.add(group)
        body = {'groups_ids': ['g1'], 'connections_ids': [], 'is_sticky': True, 'is_profile': False, 'type': 'group'}
        with self.assertLogs('sticknet.audit', level='WARNING') as logs:
            self.assertEqual(self.client.post('/api/fetch-uploaded-sks/', body).status_code, 200)
        self.assertTrue(any('group:g1' in line for line in logs.output))
        with override_settings(ENFORCE_BUNDLE_AUTH=True):
            self.assertEqual(self.client.post('/api/fetch-uploaded-sks/', body).status_code, 403)
            self.me.groups.add(group)
            self.assertEqual(self.client.post('/api/fetch-uploaded-sks/', body).status_code, 200)

    def test_throttle_shadow_then_enforced(self):
        original = BundleThrottle.THROTTLE_RATES
        BundleThrottle.THROTTLE_RATES = {'bundle': '2/min'}
        try:
            self.assertEqual(self.client.get('/api/fetch-pkb/?id=friend').status_code, 200)
            self.assertEqual(self.client.get('/api/fetch-pkb/?id=friend').status_code, 200)
            with self.assertLogs('sticknet.audit', level='WARNING') as logs:
                self.assertEqual(self.client.get('/api/fetch-pkb/?id=friend').status_code, 200)  # shadow: served
            self.assertTrue(any('throttle would deny' in line for line in logs.output))
            with override_settings(ENFORCE_BUNDLE_THROTTLE=True):
                self.assertEqual(self.client.get('/api/fetch-pkb/?id=friend').status_code, 429)
        finally:
            BundleThrottle.THROTTLE_RATES = original
            cache.clear()


class TestAuthorizationRule(APITestCase):
    """The engine rule must agree with the library rule wherever the library has an opinion, and add only the
    pending connection request on top."""

    def setUp(self):
        self.me = make_user('me')
        self.others = {name: make_user(name) for name in
                       ('stranger', 'conn_out', 'conn_in', 'groupmate', 'invitee', 'inviter', 'blocker', 'requested',
                        'requester', 'party_only')}
        o = self.others
        self.me.connections.add(o['conn_out'])
        o['conn_in'].connections.add(self.me)
        g = Group.objects.create(id='g1'); self.me.groups.add(g); o['groupmate'].groups.add(g); o['invitee'].invited_groups.add(g)
        g2 = Group.objects.create(id='g2'); o['inviter'].groups.add(g2); self.me.invited_groups.add(g2)
        o['blocker'].blocked.add(self.me); o['blocker'].connections.add(self.me)
        ConnectionRequest.objects.create(from_user=self.me, to_user=o['requested'])
        ConnectionRequest.objects.create(from_user=o['requester'], to_user=self.me)
        owner = make_user('owner'); owner.connections.add(self.me, o['party_only'])
        self.party_stick_id = str(Party.objects.create(user=owner).id) + '0'

    def test_engine_rule_matches_library_plus_pending_requests(self):
        expected = {'stranger': False, 'conn_out': True, 'conn_in': True, 'groupmate': True, 'invitee': True,
                    'inviter': True, 'blocker': False, 'requested': True, 'requester': True, 'party_only': False}
        for name, allowed in expected.items():
            self.assertEqual(is_authorized_for(self.me, name), allowed, name)
            library = stick_protocol.is_authorized_for(self.me, name)
            if name in ('requested', 'requester'):
                self.assertFalse(library, name)          # the library does not know about requests
            else:
                self.assertEqual(library, allowed, name)
        self.assertTrue(is_authorized_for(self.me, 'me'))
        self.assertFalse(is_authorized_for(self.me, 'nobody'))
        self.assertTrue(is_authorized_for(self.me, 'party_only', self.party_stick_id))
        self.assertFalse(is_authorized_for(self.me, 'stranger', self.party_stick_id))
        self.assertFalse(is_authorized_for(self.me, 'blocker', self.party_stick_id))

    def test_query_count_does_not_grow_with_targets(self):
        group = Group.objects.create(id='big'); self.me.groups.add(group)
        members = [make_user('m%d' % i) for i in range(30)]
        for member in members:
            member.groups.add(group)
        login_as(self, self.me)
        with CaptureQueriesContext(connection) as small:
            self.client.post('/api/fetch-pkbs/', {'users_id': ['m0', 'm1']})
        with CaptureQueriesContext(connection) as large:
            self.client.post('/api/fetch-pkbs/', {'users_id': ['m%d' % i for i in range(30)]})
        # The library's own bundle assembly costs a few queries per target; the authorisation check must not add
        # per-target queries on top (it did when it called the library rule for each target).
        per_target = (len(large) - len(small)) / 28
        self.assertLessEqual(per_target, 6, (len(small), len(large)))

    def test_query_count_party_only_targets(self):
        owner = make_user('owner2')
        members = [make_user('p%d' % i) for i in range(20)]
        owner.connections.add(self.me, *members)
        stick_id = str(Party.objects.create(user=owner).id) + '0'
        login_as(self, self.me)
        with CaptureQueriesContext(connection) as small:
            self.client.post('/api/fetch-pkbs/', {'users_id': ['p0', 'p1'], 'stick_id': stick_id})
        with CaptureQueriesContext(connection) as large:
            self.client.post('/api/fetch-pkbs/', {'users_id': ['p%d' % i for i in range(20)], 'stick_id': stick_id})
        # Per target: about five queries of the library's bundle assembly (as on the related-targets path) plus the
        # library's per-member session check. A bulk session-participant lookup belongs in the library (1.3.1).
        per_target = (len(large) - len(small)) / 18
        self.assertLessEqual(per_target, 10, (len(small), len(large)))

    @override_settings(ENFORCE_BUNDLE_AUTH=True)
    def test_connection_request_flow_is_allowed_end_to_end(self):
        login_as(self, self.me)
        # Sending a request: the app creates the request, then asks for a stick id with the stranger, then bundles.
        body = {'groups_ids': [], 'connections_ids': ['requested'], 'is_sticky': True, 'is_profile': False,
                'type': 'multi'}
        response = self.client.post('/api/fetch-uploaded-sks/', body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post('/api/fetch-pkbs/', {'users_id': ['me', 'requested']}).status_code, 200)
        # The same with a user nobody asked for is refused, so no Party can be created around them.
        body['connections_ids'] = ['stranger']
        self.assertEqual(self.client.post('/api/fetch-uploaded-sks/', body).status_code, 403)
        # Accepting: the receiver fetches the sender's bundle while the request still exists.
        login_as(self, self.others['requester'])
        self.assertEqual(self.client.get('/api/fetch-pkb/?id=me').status_code, 200)
        ConnectionRequest.objects.filter(from_user=self.others['requester'], to_user=self.me).delete()
        self.assertEqual(self.client.get('/api/fetch-pkb/?id=me').status_code, 403)


class TestKeyUploadAfterPasswordChange(APITestCase):
    def test_upload_with_a_deleted_token_is_refused(self):
        user = make_user('me')
        token = AuthToken.objects.create(user)[0]
        factory = APIRequestFactory()
        request = factory.post('/api/upload-pre-keys/', {'pre_keys': [], 'next_pre_key_id': 3}, format='json')
        force_authenticate(request, user=user, token=token)
        AuthToken.objects.filter(pk=token.pk).delete()              # the password change on another device ran
        response = UploadPreKeys.as_view()(request)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(PreKey.objects.filter(user=user).count(), 2)


class TestPasswordLockouts(APITestCase):
    def setUp(self):
        self.user = make_user('me', phone='+15550001111')
        self.user.set_password(TEST_PASSWORD_HASH)
        self.user.password_salt = 'salt'
        self.user.save()
        Party.objects.create(user=self.user)

    def test_login_blocks_at_fifteen_and_rearms(self):
        body = {'phone': self.user.phone, 'device_id': 'd1', 'device_name': 'x', 'password_hash': 'wrong'}
        for attempt in range(1, 15):
            limited_access(self, self.user.phone)
            response = self.client.post('/api/login/', body)
            self.assertEqual(response.data, {'correct': False, 'blocked': False, 'block_time': 10}, attempt)
        limited_access(self, self.user.phone)
        response = self.client.post('/api/login/', body)
        self.assertEqual(response.data['blocked'], True)
        # Sixteenth attempt: still blocked (the old code only blocked when the counter was exactly 15).
        limited_access(self, self.user.phone)
        response = self.client.post('/api/login/', body)
        self.assertEqual(response.data['blocked'], True)
        self.assertTrue(1 <= response.data['block_time'] <= 10)
        # Even the right password is refused while blocked.
        limited_access(self, self.user.phone)
        response = self.client.post('/api/login/', dict(body, password_hash=TEST_PASSWORD_HASH))
        self.assertEqual(response.data['correct'], False)
        # The window passes: the counter re-arms instead of staying stuck above the threshold.
        User.objects.filter(id='me').update(password_block_time=timezone.now() - datetime.timedelta(minutes=11))
        limited_access(self, self.user.phone)
        response = self.client.post('/api/login/', body)
        self.assertEqual(response.data, {'correct': False, 'blocked': False, 'block_time': 10})
        self.assertEqual(User.objects.get(id='me').password_trials, 1)

    def test_verify_password_shares_the_limit(self):
        login_as(self, self.user)
        for _ in range(14):
            response = self.client.post('/api/verify-password/', {'password': 'wrong'})
            self.assertEqual(response.data, {'verified': False, 'blocked': False, 'block_time': 0})
        response = self.client.post('/api/verify-password/', {'password': 'wrong'})
        self.assertEqual(response.data, {'verified': False, 'blocked': True, 'block_time': 10})
        response = self.client.post('/api/verify-password/', {'password': TEST_PASSWORD_HASH})
        self.assertEqual(response.data['verified'], False)
        self.assertEqual(response.data['blocked'], True)
        User.objects.filter(id='me').update(password_block_time=None, password_trials=0)
        response = self.client.post('/api/verify-password/', {'password': TEST_PASSWORD_HASH})
        self.assertEqual(response.data, {'verified': True})

    def test_web_login_uses_same_fields(self):
        self.user.email = 'me@example.com'
        self.user.save()
        limited_access(self, self.user.email)
        response = self.client.post('/api/web-login/', {'email': self.user.email, 'password_hash': 'wrong'})
        self.assertEqual(response.data, {'correct': False, 'blocked': False, 'block_time': 10})
        self.assertEqual(User.objects.get(id='me').password_trials, 1)


class TestChangePassword(APITestCase):
    def setUp(self):
        self.user = make_user('me')
        self.user.set_password(TEST_PASSWORD_HASH)
        self.user.password_salt = 'salt'
        self.user.save()
        login_as(self, self.user)
        self.device = Device.objects.create(device_id='d1', user=self.user, auth_token=self.auth_token[0])
        self.other_token = AuthToken.objects.create(self.user)          # a second device's session
        self.note = VaultNote.objects.create(user=self.user, cipher='old_note')

    def body(self, pre_ids=(1, 2), current=TEST_PASSWORD_HASH):
        return {'keys': {'current_pass': current, 'new_pass': 'new_pass', 'new_salt': NEW_SALT,
                         'pre_keys': [{'id': i, 'cipher': NEW_CIPHER, 'salt': NEW_KEY_SALT} for i in pre_ids],
                         'signed_pre_keys': [{'id': 1, 'cipher': NEW_CIPHER, 'salt': NEW_KEY_SALT}],
                         'identity_keys': [{'id': 1, 'cipher': NEW_CIPHER, 'salt': NEW_KEY_SALT}]},
                'vault_cipher': {'files_cipher': [], 'notes_cipher': [{'id': self.note.id, 'cipher': 'new_note'}],
                                 'profile': {}},
                'device_id': 'd1'}

    def assert_nothing_changed(self):
        self.assertTrue(User.objects.get(id='me').check_password(TEST_PASSWORD_HASH))
        self.assertEqual(VaultNote.objects.get(id=self.note.id).cipher, 'old_note')
        self.assertEqual(set(PreKey.objects.filter(user=self.user).values_list('cipher', flat=True)), {'c'})
        self.assertEqual(AuthToken.objects.filter(user=self.user).count(), 2)

    def test_incomplete_key_set_is_refused_and_writes_nothing(self):
        # PreKey 2 was generated on another device after this one logged in; it is missing from the submission.
        response = self.client.post('/api/change-password/', self.body(pre_ids=(1,)), format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'success': False, 'reason': 'incomplete'})
        self.assert_nothing_changed()

    def test_wrong_password_is_refused_first_and_counted(self):
        response = self.client.post('/api/change-password/', self.body(current='wrong'), format='json')
        self.assertEqual(response.data, {'success': False, 'reason': 'wrong_password'})
        self.assert_nothing_changed()
        self.assertEqual(User.objects.get(id='me').password_trials, 1)

    def test_blocked_account_is_refused(self):
        User.objects.filter(id='me').update(password_trials=15, password_block_time=timezone.now())
        response = self.client.post('/api/change-password/', self.body(), format='json')
        self.assertEqual(response.data['success'], False)
        self.assertEqual(response.data['reason'], 'blocked')
        self.assert_nothing_changed()

    def test_complete_submission_changes_everything_and_logs_other_devices_out(self):
        response = self.client.post('/api/change-password/', self.body(), format='json')
        self.assertEqual(response.data, {'success': True})
        user = User.objects.get(id='me')
        self.assertTrue(user.check_password('new_pass'))
        self.assertEqual(user.password_salt, NEW_SALT)
        self.assertEqual(VaultNote.objects.get(id=self.note.id).cipher, 'new_note')
        self.assertEqual(set(PreKey.objects.filter(user=user).values_list('cipher', flat=True)), {NEW_CIPHER})
        self.assertEqual(IdentityKey.objects.get(user=user).cipher, NEW_CIPHER)
        self.assertEqual(SignedPreKey.objects.get(user=user).cipher, NEW_CIPHER)
        remaining = AuthToken.objects.filter(user=user)
        self.assertEqual(remaining.count(), 1)
        self.assertEqual(remaining.first().token_key, self.auth_token[0].token_key)
