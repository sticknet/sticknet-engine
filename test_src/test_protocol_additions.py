"""
The engine side of server library 1.4.0: backup format v2 accepted wherever a key cipher is validated, the upgrade of
an account's ciphers under the password lockout, identity key rotations carrying their signed prekey and their chain,
standard sender keys naming the recipient's identity key, the chain fetch, the identity mode, and the change-password
payload checked before anything runs.
"""
import base64

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from stick_protocol.models import DecryptionSenderKey, IdentityKey, PreKey, SignedPreKey
from users.models import AppSettings, Device, User
from vault.models import VaultNote

from .test_access_controls import make_user, login_as, TEST_PASSWORD_HASH, NEW_SALT, STICK_ID
from .test_keys_lifecycle import PUB, PUB2, CIPHER, SALT, SIG, b64

V2_CIPHER = base64.b64encode(bytes([0x02, 0x01]) + bytes([0x44]) * 60).decode()   # marker, set 0x01, 60 more bytes
V2_CIPHER_SET_2 = base64.b64encode(bytes([0x02, 0x02]) + bytes([0x45]) * 60).decode()
V2_UNKNOWN_SET = base64.b64encode(bytes([0x02, 0x09]) + bytes([0x46]) * 60).decode()
NEITHER = b64(0x47, 63)
ACCOUNT_SALT = b64(0x55, 32)


def user_with_password(uid):
    user = make_user(uid)
    user.set_password(TEST_PASSWORD_HASH)
    user.password_salt = SALT
    user.save()
    return user


class TestBackupFormatV2AtTheApi(APITestCase):
    def setUp(self):
        self.me = user_with_password('me')
        login_as(self, self.me)

    def test_key_uploads_take_both_formats_and_refuse_anything_else(self):
        good = {'id': 5, 'public': PUB, 'salt': SALT}
        self.assertEqual(self.client.post('/api/upload-pre-keys/', {'pre_keys': [dict(good, cipher=CIPHER)], 'next_pre_key_id': 6}, format='json').status_code, 200)
        self.assertEqual(self.client.post('/api/upload-pre-keys/', {'pre_keys': [dict(good, id=6, cipher=V2_CIPHER)], 'next_pre_key_id': 7}, format='json').status_code, 200)
        self.assertEqual(self.client.post('/api/upload-pre-keys/', {'pre_keys': [dict(good, id=7, cipher=V2_CIPHER_SET_2)], 'next_pre_key_id': 8}, format='json').status_code, 200)
        for bad in (V2_UNKNOWN_SET, NEITHER, b64(0x02, 64)[:-4] + 'AAA=', 'not base64'):
            response = self.client.post('/api/upload-pre-keys/', {'pre_keys': [dict(good, id=8, cipher=bad)], 'next_pre_key_id': 9}, format='json')
            self.assertEqual(response.status_code, 400, bad)
        self.assertEqual(set(PreKey.objects.filter(user=self.me).values_list('key_id', flat=True)), {1, 2, 5, 6, 7})
        # A v1 cipher that happens to start with the v2 marker is still 64 bytes, still v1: accepted.
        self.assertEqual(self.client.post('/api/upload-pre-keys/', {'pre_keys': [dict(good, id=8, cipher=b64(0x02, 64))], 'next_pre_key_id': 9}, format='json').status_code, 200)

    def full_set(self, cipher, salt=ACCOUNT_SALT, current=TEST_PASSWORD_HASH):
        entries = lambda model: [{'id': k, 'cipher': cipher, 'salt': salt} for k in model.objects.filter(user=self.me).values_list('key_id', flat=True)]
        return {'current_pass': current, 'pre_keys': entries(PreKey), 'signed_pre_keys': entries(SignedPreKey), 'identity_keys': entries(IdentityKey)}

    def test_the_upgrade_moves_every_cipher_to_v2_and_leaves_the_password_alone(self):
        response = self.client.post('/api/upgrade-key-ciphers/', self.full_set(V2_CIPHER), format='json')
        self.assertEqual(response.data, {'success': True})
        for model in (PreKey, SignedPreKey, IdentityKey):
            self.assertEqual(set(model.objects.filter(user=self.me).values_list('cipher', 'salt')), {(V2_CIPHER, ACCOUNT_SALT)})
        user = User.objects.get(id='me')
        self.assertTrue(user.check_password(TEST_PASSWORD_HASH))
        self.assertEqual((user.password_salt, user.password_trials), (SALT, 0))

    def test_a_wrong_password_on_the_upgrade_counts_and_a_blocked_account_is_refused(self):
        response = self.client.post('/api/upgrade-key-ciphers/', self.full_set(V2_CIPHER, current='wrong'), format='json')
        self.assertEqual(response.data, {'success': False, 'reason': 'wrong_password', 'block_time': 0})
        self.assertEqual(User.objects.get(id='me').password_trials, 1)
        self.assertEqual(IdentityKey.objects.get(user=self.me).cipher, 'c', 'nothing written')
        User.objects.filter(id='me').update(password_trials=15, password_block_time=timezone.now())
        response = self.client.post('/api/upgrade-key-ciphers/', self.full_set(V2_CIPHER), format='json')
        self.assertEqual(response.data['reason'], 'blocked')
        self.assertEqual(IdentityKey.objects.get(user=self.me).cipher, 'c')

    def test_other_refusals_of_the_upgrade_are_not_password_failures(self):
        User.objects.filter(id='me').update(password_trials=3)
        # A v1 cipher in an upgrade is the wrong format; a missing key is incomplete. Neither counts, and a right
        # password resets the counter as a login would.
        self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', self.full_set(CIPHER), format='json').data, {'success': False, 'reason': 'wrong_format'})
        partial = self.full_set(V2_CIPHER)
        partial['pre_keys'] = partial['pre_keys'][1:]
        self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', partial, format='json').data, {'success': False, 'reason': 'incomplete'})
        mixed = self.full_set(V2_CIPHER)
        mixed['pre_keys'][0]['salt'] = b64(0x56, 32)
        self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', mixed, format='json').data, {'success': False, 'reason': 'salt_mismatch'})
        self.assertEqual(User.objects.get(id='me').password_trials, 0)
        self.assertEqual(IdentityKey.objects.get(user=self.me).cipher, 'c')

    def test_a_malformed_upgrade_is_400_before_the_password_is_looked_at(self):
        User.objects.filter(id='me').update(password_trials=3)
        for body in ({'current_pass': TEST_PASSWORD_HASH}, [], dict(self.full_set(V2_CIPHER), pre_keys='x'),
                     dict(self.full_set(V2_CIPHER), identity_keys=[{'id': 1, 'cipher': V2_CIPHER}]),
                     dict(self.full_set(V2_CIPHER, salt=b64(0x55, 31))),
                     dict(self.full_set(V2_CIPHER, current='wrong'), current_pass=None)):
            self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', body, format='json').status_code, 400, body)
        self.assertEqual(User.objects.get(id='me').password_trials, 3, 'a malformed request is not an attempt')


class TestChangePasswordPayload(APITestCase):
    def setUp(self):
        self.me = user_with_password('me')
        login_as(self, self.me)
        Device.objects.create(device_id='d1', user=self.me, auth_token=self.auth_token[0])
        self.note = VaultNote.objects.create(user=self.me, cipher='old_note')

    def body(self, **changes):
        entries = lambda model: [{'id': k, 'cipher': V2_CIPHER, 'salt': ACCOUNT_SALT} for k in model.objects.filter(user=self.me).values_list('key_id', flat=True)]
        body = {'keys': {'current_pass': TEST_PASSWORD_HASH, 'new_pass': 'new_pass', 'new_salt': NEW_SALT,
                         'pre_keys': entries(PreKey), 'signed_pre_keys': entries(SignedPreKey), 'identity_keys': entries(IdentityKey)},
                'vault_cipher': {'files_cipher': [], 'notes_cipher': [{'id': self.note.id, 'cipher': 'new_note'}], 'profile': {}},
                'device_id': 'd1'}
        body.update(changes)
        return body

    def test_a_v2_password_change_goes_through_and_missing_vault_rows_are_skipped(self):
        from vault.models import File
        kept = File.objects.create(user=self.me, cipher='old file cipher', preview_cipher='old preview', name='f', is_folder=False)
        empty = File.objects.create(user=self.me, cipher=None, name='g', is_folder=False)
        body = self.body()
        body['vault_cipher']['notes_cipher'].append({'id': 999999, 'cipher': 'for a note that is gone'})
        body['vault_cipher']['files_cipher'] += [{'id': 999999, 'cipher': 'x', 'preview_cipher': 'y'},
                                                 {'id': kept.id, 'cipher': 'new file cipher'},
                                                 # What the app sends back for a file the engine served with a null cipher.
                                                 {'id': empty.id, 'cipher': None}]
        body['vault_cipher']['profile'] = {'profile_picture_cipher': None}
        response = self.client.post('/api/change-password/', body, format='json')
        self.assertEqual(response.data, {'success': True})
        self.assertTrue(User.objects.get(id='me').check_password('new_pass'))
        self.assertEqual(VaultNote.objects.get(id=self.note.id).cipher, 'new_note')
        self.assertEqual(set(PreKey.objects.filter(user=self.me).values_list('cipher', flat=True)), {V2_CIPHER})
        kept.refresh_from_db(); empty.refresh_from_db()
        self.assertEqual((kept.cipher, kept.preview_cipher), ('new file cipher', 'old preview'), 'a preview not resent stays')
        self.assertIsNone(empty.cipher)

    def test_an_account_with_more_prekeys_than_one_upload_can_carry_still_changes_its_password(self):
        PreKey.objects.bulk_create([PreKey(key_id=k, public='pk', cipher='c', salt='s', user=self.me, used=True) for k in range(100, 1100)])
        response = self.client.post('/api/change-password/', self.body(), format='json')
        self.assertEqual(response.data, {'success': True})
        self.assertEqual(PreKey.objects.filter(user=self.me, cipher=V2_CIPHER).count(), 1002)

    def test_format_problems_come_back_as_reasons_and_shape_problems_as_400(self):
        mixed = self.body()
        mixed['keys']['pre_keys'][0]['cipher'] = CIPHER
        self.assertEqual(self.client.post('/api/change-password/', mixed, format='json').data, {'success': False, 'reason': 'wrong_format'})
        two_salts = self.body()
        two_salts['keys']['pre_keys'][0]['salt'] = b64(0x56, 32)
        self.assertEqual(self.client.post('/api/change-password/', two_salts, format='json').data, {'success': False, 'reason': 'salt_mismatch'})
        bad_shapes = []
        for change in ({'keys': 'x'}, {'vault_cipher': []}, {'device_id': ''}):
            bad_shapes.append(self.body(**change))
        no_salt = self.body(); del no_salt['keys']['new_salt']
        short_salt = self.body(); short_salt['keys']['new_salt'] = b64(0x10, 31)
        junk_cipher = self.body(); junk_cipher['keys']['identity_keys'][0]['cipher'] = 'junk'
        no_notes = self.body(); del no_notes['vault_cipher']['notes_cipher']
        bad_note = self.body(); bad_note['vault_cipher']['notes_cipher'] = [{'cipher': 'x'}]
        string_id = self.body(); string_id['vault_cipher']['files_cipher'] = [{'id': 'no-such-file', 'cipher': 'x'}]
        bad_shapes += [no_salt, short_salt, junk_cipher, no_notes, bad_note, string_id]
        for body in bad_shapes:
            self.assertEqual(self.client.post('/api/change-password/', body, format='json').status_code, 400, body)
        self.assertTrue(User.objects.get(id='me').check_password(TEST_PASSWORD_HASH))
        self.assertEqual(VaultNote.objects.get(id=self.note.id).cipher, 'old_note')
        self.assertEqual(User.objects.get(id='me').password_trials, 0)


class TestIdentityKeyRotationAtTheApi(APITestCase):
    def setUp(self):
        self.me = make_user('me')
        login_as(self, self.me)
        self.ik = {'id': 2, 'public': PUB, 'cipher': CIPHER, 'salt': SALT, 'timestamp': 1700000000000}
        self.spk = {'id': 2, 'public': PUB, 'signature': SIG, 'cipher': CIPHER, 'salt': SALT, 'timestamp': '1700000000000'}

    def active(self, model):
        return list(model.objects.filter(user=self.me, active=True).values_list('key_id', flat=True))

    def test_an_identity_key_with_its_signed_prekey_and_chain_is_stored_as_one(self):
        body = dict(self.ik, signed_pre_key=self.spk, prev_key_id=1, signature=SIG)
        self.assertEqual(self.client.post('/api/update-active-ik/', body, format='json').status_code, 200)
        self.assertEqual((self.active(IdentityKey), self.active(SignedPreKey)), ([2], [2]))
        row = IdentityKey.objects.get(user=self.me, key_id=2)
        self.assertEqual((row.prev_key_id, row.signature), (1, SIG))
        # The bare upload the current app sends still works.
        self.assertEqual(self.client.post('/api/update-active-ik/', dict(self.ik, id=3, public=PUB2), format='json').status_code, 200)
        self.assertEqual(self.active(IdentityKey), [3])

    def test_malformed_nested_material_and_chains_are_400_and_conflicts_409(self):
        for body, why in ((dict(self.ik, signed_pre_key='x'), 'signed prekey not an object'),
                          (dict(self.ik, signed_pre_key=dict(self.spk, signature='short')), 'bad signature in the signed prekey'),
                          (dict(self.ik, signed_pre_key={k: v for k, v in self.spk.items() if k != 'cipher'}), 'cipher missing'),
                          (dict(self.ik, prev_key_id=1), 'chain signature missing'),
                          (dict(self.ik, signature=SIG), 'prev_key_id missing'),
                          (dict(self.ik, prev_key_id='one', signature=SIG), 'prev_key_id not an id'),
                          (dict(self.ik, prev_key_id=9, signature=SIG), 'predecessor the user does not hold (library)'),
                          (dict(self.ik, prev_key_id=2, signature=SIG), 'its own predecessor (library)')):
            self.assertEqual(self.client.post('/api/update-active-ik/', body, format='json').status_code, 400, why)
        self.assertEqual((self.active(IdentityKey), self.active(SignedPreKey)), ([1], [1]))
        self.assertFalse(IdentityKey.objects.filter(user=self.me, key_id=2).exists())
        # The signed prekey's id is taken by other material: the whole upload is a conflict, nothing changes.
        self.assertEqual(self.client.post('/api/update-active-ik/', dict(self.ik, signed_pre_key=dict(self.spk, id=1, public=PUB2)), format='json').status_code, 409)
        self.assertEqual((self.active(IdentityKey), self.active(SignedPreKey)), ([1], [1]))

    def test_the_chain_fetch_serves_the_chain_and_follows_the_bundle_authorisation(self):
        self.client.post('/api/update-active-ik/', dict(self.ik, prev_key_id=1, signature=SIG), format='json')
        other = make_user('other')
        self.me.connections.add(other)
        login_as(self, other)
        response = self.client.get('/api/fetch-ik-chain/?id=me')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['active_id'], 2)
        self.assertEqual([entry['id'] for entry in response.data['chain']], [1, 2])
        self.assertEqual(response.data['chain'][1]['signature'], SIG)
        self.assertEqual([e['id'] for e in self.client.get('/api/fetch-ik-chain/?id=me&key_id=1').data['chain']], [1])
        self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=me&key_id=x').status_code, 400)
        self.assertEqual(self.client.get('/api/fetch-ik-chain/').status_code, 400)
        self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=nobody').status_code, 404)
        stranger = make_user('stranger')
        login_as(self, stranger)
        self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=me').status_code, 200, 'shadow mode serves and logs')
        with override_settings(ENFORCE_BUNDLE_AUTH=True):
            self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=me').status_code, 403)
            login_as(self, other)
            self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=me').status_code, 200)

    def test_bundles_carry_the_chain(self):
        self.client.post('/api/update-active-ik/', dict(self.ik, prev_key_id=1, signature=SIG), format='json')
        other = make_user('other')
        self.me.connections.add(other)
        login_as(self, other)
        bundle = self.client.get('/api/fetch-pkb/?id=me').data
        self.assertEqual((bundle['identity_key_id'], [e['id'] for e in bundle['identity_key_chain']]), (2, [1, 2]))
        bundles = self.client.post('/api/fetch-pkbs/', {'users_id': ['me']}, format='json').data['bundles']
        self.assertEqual([e['id'] for e in bundles['me']['identity_key_chain']], [1, 2])


class TestStandardSenderKeysNameTheIdentityKey(APITestCase):
    def setUp(self):
        self.me = make_user('me', one_time_id='me-otid')
        self.bob = make_user('bob', one_time_id='bob-otid')
        from groups.models import Group
        group = Group.objects.create(id='g1')
        self.me.groups.add(group)
        self.bob.groups.add(group)
        login_as(self, self.me)

    def test_the_object_form_links_the_identity_key_and_the_fetch_returns_it(self):
        body = {'stick_id': 'g1', 'keys_to_upload': {'bob-otid': {'key': 'sealed', 'identity_key_id': 1, 'for_user': 'bob'}, 'carol-otid': 'plain'}}
        self.assertEqual(self.client.post('/api/upload-standard-sks/', body, format='json').status_code, 200)
        self.assertEqual(DecryptionSenderKey.objects.get(for_one_time_id='bob-otid').identity_key.key_id, 1)
        self.assertIsNone(DecryptionSenderKey.objects.get(for_one_time_id='carol-otid').identity_key)
        login_as(self, self.bob)
        response = self.client.post('/api/fetch-standard-sks/', {'group_id': 'g1', 'stick_id': 'g1', 'keys_to_fetch': ['me-otid']}, format='json')
        self.assertEqual(response.data, {'sender_keys': {'me-otid': 'sealed'}, 'identity_key_ids': {'me-otid': 1}})

    def test_the_public_part_names_the_key_too_and_inconsistent_entries_are_400(self):
        IdentityKey.objects.filter(user=self.bob).update(public=PUB2)
        body = {'stick_id': 'g1', 'keys_to_upload': {'bob-otid': {'key': 'sealed', 'identity_key_public': PUB2}}}
        self.assertEqual(self.client.post('/api/upload-standard-sks/', body, format='json').status_code, 200)
        DecryptionSenderKey.objects.all().delete()
        for entry, why in (({'key': 'sealed'}, 'no identity key named'),
                           ({'key': 'sealed', 'identity_key_id': 'x'}, 'id not an int'),
                           ({'key': 'sealed', 'identity_key_public': 'short'}, 'public not 33 bytes'),
                           ({'identity_key_id': 1}, 'key missing'),
                           ({'key': 'sealed', 'identity_key_id': 7}, 'a key bob does not hold (library)'),
                           ({'key': 'sealed', 'identity_key_id': 1, 'for_user': 'me'}, 'for_user names another user (library)')):
            body = {'stick_id': 'g1', 'keys_to_upload': {'bob-otid': entry, 'carol-otid': 'plain'}}
            self.assertEqual(self.client.post('/api/upload-standard-sks/', body, format='json').status_code, 400, why)
        self.assertFalse(DecryptionSenderKey.objects.exists(), 'a refused batch stores nothing, the plain entry included')

    def test_a_sticky_sender_key_naming_an_identity_key_the_recipient_never_had_is_400_not_500(self):
        body = {'pre_key_id': 1, 'identity_key_id': 42, 'key': 'k', 'stick_id': STICK_ID, 'for_user': 'bob'}
        self.assertEqual(self.client.post('/api/upload-sk/', body, format='json').status_code, 400)
        self.assertFalse(DecryptionSenderKey.objects.exists())


class TestIdentityMode(APITestCase):
    def test_the_login_bundle_and_the_app_settings_carry_the_mode(self):
        AppSettings.objects.create(id=1, minViableIOSVersion='1.0', minViableAndroidVersion='1.0')
        response = self.client.get('/api/get-app-settings/')
        self.assertEqual(response.data['identityMode'], 'warn')
        from keys.protocol import stick_protocol
        self.assertEqual(stick_protocol.identity_mode, 'warn')
