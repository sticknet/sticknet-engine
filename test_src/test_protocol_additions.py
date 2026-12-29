"""
The engine side of server library 1.4.0: backup format v2 accepted wherever a key cipher is validated, the upgrade of
an account's ciphers under the password lockout, identity key rotations carrying their signed prekey and their chain,
standard sender keys naming the recipient's identity key, the chain fetch, the identity mode, and the change-password
payload checked before anything runs.
"""
import base64

from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from knox.models import AuthToken
from rest_framework.test import APITestCase, APIRequestFactory, force_authenticate

from stick_protocol.models import DecryptionSenderKey, IdentityKey, Party, PreKey, SignedPreKey
from users.models import AppSettings, Device, ProfilePicture, User
from vault.models import File, VaultNote
from vault.views import UploadFiles, CreateVaultNote, UpdateVaultNote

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

    def test_refusals_decided_before_the_password_neither_count_nor_clear_the_counter(self):
        # The library refuses a malformed set (v1 ciphers, two salts) before it looks at the password, so a caller
        # could pair a wrong password with such a set on purpose: the counter must not move either way.
        User.objects.filter(id='me').update(password_trials=3)
        self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', self.full_set(CIPHER, current='wrong'), format='json').data,
                         {'success': False, 'reason': 'wrong_format'})
        mixed = self.full_set(V2_CIPHER, current='wrong')
        mixed['pre_keys'][0]['salt'] = b64(0x56, 32)
        self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', mixed, format='json').data, {'success': False, 'reason': 'salt_mismatch'})
        self.assertEqual(User.objects.get(id='me').password_trials, 3, 'neither counted nor reset')
        self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', self.full_set(CIPHER), format='json').data, {'success': False, 'reason': 'wrong_format'})
        self.assertEqual(User.objects.get(id='me').password_trials, 3, 'a right password is not proven by a set the library never checked it for')
        # `incomplete` is decided after the password was proven: it clears the counter like a login would.
        partial = self.full_set(V2_CIPHER)
        partial['pre_keys'] = partial['pre_keys'][1:]
        self.assertEqual(self.client.post('/api/upgrade-key-ciphers/', partial, format='json').data, {'success': False, 'reason': 'incomplete'})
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


class TestFetchKeyBundle(APITestCase):
    """The caller's own full key set against the password, for a password change that must cover every key."""

    def setUp(self):
        self.me = user_with_password('me')
        login_as(self, self.me)

    def test_the_right_password_returns_the_full_set_as_login_does(self):
        response = self.client.post('/api/fetch-key-bundle/', {'password_hash': TEST_PASSWORD_HASH}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['verified'])
        bundle = response.data['bundle']
        self.assertEqual(set(bundle), {'identity_keys', 'signed_pre_keys', 'pre_keys'})
        self.assertEqual({k['id'] for k in bundle['pre_keys']}, set(PreKey.objects.filter(user=self.me).values_list('key_id', flat=True)))
        self.assertEqual({k['id'] for k in bundle['identity_keys']}, set(IdentityKey.objects.filter(user=self.me).values_list('key_id', flat=True)))
        self.assertEqual({k['id'] for k in bundle['signed_pre_keys']}, set(SignedPreKey.objects.filter(user=self.me).values_list('key_id', flat=True)))
        for key in bundle['pre_keys'] + bundle['identity_keys'] + bundle['signed_pre_keys']:
            self.assertEqual(set(key), {'id', 'public', 'cipher', 'salt'})
        self.assertEqual(User.objects.get(id='me').password_trials, 0)
        # Not a login: the device's one-time id (its chat id) is left alone, and no device is created.
        device = Device.objects.create(user=self.me, device_id='d1', name='phone', chat_id='otid-before')
        self.client.post('/api/fetch-key-bundle/', {'password_hash': TEST_PASSWORD_HASH}, format='json')
        self.assertEqual(Device.objects.get(pk=device.pk).chat_id, 'otid-before')
        self.assertEqual(Device.objects.filter(user=self.me).count(), 1)
        # Keys another device added since this one logged in are part of the set: the point of the endpoint.
        PreKey.objects.create(key_id=77, public='pk', cipher='c', user=self.me, salt='s')
        response = self.client.post('/api/fetch-key-bundle/', {'password_hash': TEST_PASSWORD_HASH}, format='json')
        self.assertIn(77, {k['id'] for k in response.data['bundle']['pre_keys']})
        # Another user's keys are never in it: rows with ids this account does not have, one per table.
        other = user_with_password('other')
        IdentityKey.objects.create(key_id=901, public='ik', cipher='c', user=other, salt='s', active=False, timestamp=1)
        SignedPreKey.objects.create(key_id=902, public='spk', signature='g', cipher='c', user=other, salt='s', active=False, timestamp=1)
        PreKey.objects.create(key_id=903, public='pk', cipher='c', user=other, salt='s')
        response = self.client.post('/api/fetch-key-bundle/', {'password_hash': TEST_PASSWORD_HASH}, format='json')
        bundle = response.data['bundle']
        self.assertNotIn(901, {k['id'] for k in bundle['identity_keys']})
        self.assertNotIn(902, {k['id'] for k in bundle['signed_pre_keys']})
        self.assertNotIn(903, {k['id'] for k in bundle['pre_keys']})
        self.assertEqual(len(bundle['identity_keys']), IdentityKey.objects.filter(user=self.me).count())
        self.assertEqual(len(bundle['signed_pre_keys']), SignedPreKey.objects.filter(user=self.me).count())
        self.assertEqual(len(bundle['pre_keys']), PreKey.objects.filter(user=self.me).count())

    def test_a_wrong_password_counts_and_a_blocked_account_is_refused(self):
        response = self.client.post('/api/fetch-key-bundle/', {'password_hash': 'wrong'}, format='json')
        self.assertEqual(response.data, {'verified': False, 'blocked': False, 'block_time': 0})
        self.assertEqual(User.objects.get(id='me').password_trials, 1)
        self.me.password_trials = settings.PASSWORD_MAX_ATTEMPTS
        self.me.password_block_time = timezone.now()
        self.me.save()
        response = self.client.post('/api/fetch-key-bundle/', {'password_hash': TEST_PASSWORD_HASH}, format='json')
        self.assertFalse(response.data['verified'])
        self.assertTrue(response.data['blocked'])

    def test_the_shape_is_checked_and_a_login_token_is_not_enough(self):
        self.assertEqual(self.client.post('/api/fetch-key-bundle/', {}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/fetch-key-bundle/', {'password_hash': 7}, format='json').status_code, 400)
        self.client.credentials()
        self.assertEqual(self.client.post('/api/fetch-key-bundle/', {'password_hash': TEST_PASSWORD_HASH}, format='json').status_code, 401)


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
        File.objects.create(user=self.me, name='folder', is_folder=True, folder_type='normal')  # folders carry no cipher
        body = self.body()
        body['vault_cipher']['notes_cipher'].append({'id': 999999, 'cipher': 'for a note that is gone'})
        body['vault_cipher']['files_cipher'] += [{'id': 999999, 'cipher': 'x', 'preview_cipher': 'y'},
                                                 {'id': kept.id, 'cipher': 'new file cipher', 'preview_cipher': 'new preview'},
                                                 # What the app sends back for a file the engine served with a null cipher.
                                                 {'id': empty.id, 'cipher': None}]
        body['vault_cipher']['profile'] = {'profile_picture_cipher': None}
        response = self.client.post('/api/change-password/', body, format='json')
        self.assertEqual(response.data, {'success': True})
        self.assertTrue(User.objects.get(id='me').check_password('new_pass'))
        self.assertEqual(VaultNote.objects.get(id=self.note.id).cipher, 'new_note')
        self.assertEqual(set(PreKey.objects.filter(user=self.me).values_list('cipher', flat=True)), {V2_CIPHER})
        kept.refresh_from_db(); empty.refresh_from_db()
        self.assertEqual((kept.cipher, kept.preview_cipher), ('new file cipher', 'new preview'))
        self.assertIsNone(empty.cipher)

    def assert_untouched(self, trials=0):
        user = User.objects.get(id='me')
        self.assertTrue(user.check_password(TEST_PASSWORD_HASH))
        self.assertEqual(user.password_trials, trials)
        self.assertEqual(VaultNote.objects.get(id=self.note.id).cipher, 'old_note')
        self.assertEqual(IdentityKey.objects.get(user=self.me).cipher, 'c')
        self.assertEqual(AuthToken.objects.filter(user=self.me).count(), 1)

    def test_a_vault_row_left_under_the_old_password_refuses_the_change_before_anything_is_written(self):
        # The same rule the library applies to the keys: a row not re-encrypted would be unreadable for good.
        file = File.objects.create(user=self.me, cipher='file cipher', preview_cipher='preview', name='f', is_folder=False)
        picture = ProfilePicture.objects.create(cipher='c', self_cipher='own view')
        User.objects.filter(id='me').update(profile_picture=picture)
        cases = []
        no_note = self.body(); no_note['vault_cipher']['notes_cipher'] = []
        cases.append((no_note, 'note:%s' % self.note.id))
        null_note = self.body(); null_note['vault_cipher']['notes_cipher'] = [{'id': self.note.id, 'cipher': None}]
        cases.append((null_note, 'note:%s' % self.note.id))
        twice = self.body(); twice['vault_cipher']['notes_cipher'] *= 2
        cases.append((twice, 'note:%s:duplicate' % self.note.id))
        no_file = self.body()
        cases.append((no_file, 'file:%s' % file.id))
        no_preview = self.body(); no_preview['vault_cipher']['files_cipher'] = [{'id': file.id, 'cipher': 'new'}]
        cases.append((no_preview, 'file:%s:preview' % file.id))
        null_file = self.body(); null_file['vault_cipher']['files_cipher'] = [{'id': file.id, 'cipher': None, 'preview_cipher': 'p'}]
        cases.append((null_file, 'file:%s' % file.id))
        no_picture = self.body(); no_picture['vault_cipher']['files_cipher'] = [{'id': file.id, 'cipher': 'new', 'preview_cipher': 'p'}]
        cases.append((no_picture, 'profile_picture'))
        for body, gap in cases:
            response = self.client.post('/api/change-password/', body, format='json')
            self.assertEqual((response.data['success'], response.data['reason']), (False, 'incomplete'), gap)
            self.assertIn(gap, response.data['detail'], gap)
        self.assert_untouched()
        # The complete request goes through, with the wrong password still refused first by the library.
        complete = self.body()
        complete['vault_cipher']['files_cipher'] = [{'id': file.id, 'cipher': 'new', 'preview_cipher': 'p'}]
        complete['vault_cipher']['profile'] = {'profile_picture_cipher': 'new own view'}
        wrong = {**complete, 'keys': {**complete['keys'], 'current_pass': 'wrong'}}
        self.assertEqual(self.client.post('/api/change-password/', wrong, format='json').data, {'success': False, 'reason': 'wrong_password'})
        self.assert_untouched(trials=1)
        self.assertEqual(self.client.post('/api/change-password/', complete, format='json').data, {'success': True})
        file.refresh_from_db(); picture.refresh_from_db()
        self.assertEqual((file.cipher, file.preview_cipher, picture.self_cipher), ('new', 'p', 'new own view'))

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
        # The keys the chain does not reach travel beside it (server library 1.4.1): none here, key 1 is the root.
        self.assertEqual(response.data['prior_identity_keys'], [])
        login_as(self, self.me)
        self.client.post('/api/update-active-ik/', dict(self.ik, id=3, public=PUB2), format='json')  # an older client restarts the chain
        login_as(self, other)
        response = self.client.get('/api/fetch-ik-chain/?id=me')
        self.assertEqual(([e['id'] for e in response.data['chain']], [k['id'] for k in response.data['prior_identity_keys']]), ([3], [1, 2]))
        self.assertEqual(set(response.data['prior_identity_keys'][0]), {'id', 'public', 'timestamp'})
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
        self.assertEqual((bundle['prior_identity_keys'], bundles['me']['prior_identity_keys']), ([], []))
        login_as(self, self.me)
        self.client.post('/api/update-active-ik/', dict(self.ik, id=3, public=PUB2), format='json')
        login_as(self, other)
        self.assertEqual([k['id'] for k in self.client.get('/api/fetch-pkb/?id=me').data['prior_identity_keys']], [1, 2])
        bundles = self.client.post('/api/fetch-pkbs/', {'users_id': ['me']}, format='json').data['bundles']
        self.assertEqual([k['id'] for k in bundles['me']['prior_identity_keys']], [1, 2])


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


class TestVaultWritesAfterPasswordChange(APITestCase):
    """A Vault write that authenticated before a password change on another device must not land after it."""

    def setUp(self):
        self.me = make_user('me')
        File.objects.create(user=self.me, name='Home', is_folder=True, folder_type='home')
        self.note = VaultNote.objects.create(user=self.me, cipher='old')
        self.token = AuthToken.objects.create(self.me)[0]
        self.factory = APIRequestFactory()

    def stale(self, view, path, body):
        request = self.factory.post(path, body, format='json')
        force_authenticate(request, user=self.me, token=self.token)
        AuthToken.objects.filter(pk=self.token.pk).delete()   # the password change on another device ran
        return view.as_view()(request)

    def test_files_notes_and_note_updates_from_a_logged_out_device_are_refused(self):
        file_body = {'files': [{'uri_key': 'u', 'cipher': 'old-password-cipher', 'file_size': 1, 'name': 'f', 'type': 't',
                                'duration': 0, 'is_photo': False, 'created_at': 1}], 'folder_id': 'home'}
        self.assertEqual(self.stale(UploadFiles, '/api/upload-files/', file_body).status_code, 401)
        self.assertFalse(File.objects.filter(user=self.me, is_folder=False).exists())
        self.token = AuthToken.objects.create(self.me)[0]
        self.assertEqual(self.stale(CreateVaultNote, '/api/create-vault-note/', {'cipher': 'x'}).status_code, 401)
        self.token = AuthToken.objects.create(self.me)[0]
        self.assertEqual(self.stale(UpdateVaultNote, '/api/update-vault-note/', {'id': self.note.id, 'cipher': 'x'}).status_code, 401)
        self.assertEqual(VaultNote.objects.get(id=self.note.id).cipher, 'old')
        self.assertEqual(VaultNote.objects.filter(user=self.me).count(), 1)


class TestChainFetchForSessionParticipants(APITestCase):
    def test_two_participants_of_a_session_who_are_otherwise_strangers_can_fetch_the_chain_for_it(self):
        me, peer, owner = make_user('me'), make_user('peer'), make_user('owner')
        owner.connections.add(me, peer)
        stick_id = str(Party.objects.create(user=owner).id) + '0'
        login_as(self, me)
        with override_settings(ENFORCE_BUNDLE_AUTH=True):
            self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=peer').status_code, 403)
            self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=peer&stick_id=%s' % stick_id).status_code, 200)
            self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=peer&stickId=%s' % stick_id).status_code, 200)
            self.assertEqual(self.client.get('/api/fetch-pkb/?id=peer&stick_id=%s' % stick_id).status_code, 200, 'same rule as the bundle')
            self.assertEqual(self.client.get('/api/fetch-ik-chain/?id=peer&stick_id=%s' % ('x' * 101)).status_code, 400)
