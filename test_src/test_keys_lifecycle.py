"""
The life cycle of stored keys and the shape of what reaches them: pruning of used PreKeys, identity and signed-prekey
rotations (one active key, idempotent retries, conflicts), the bulk authorisation helpers, and request validation on
the key endpoints, exercised through the server library as the engine installs it.
"""
import base64
import datetime
import io

from django.core.management import call_command, CommandError
from django.utils import timezone
from rest_framework.test import APITestCase

from groups.models import Group
from keys.protocol import stick_protocol
from stick_protocol.models import EncryptionSenderKey, DecryptionSenderKey, IdentityKey, SignedPreKey, PreKey, Party
from stick_protocol.stick_protocol import StickProtocol, KeyIdConflict
from users.models import User, Device

from .test_access_controls import make_user, login_as, TEST_PASSWORD_HASH, PARTY_ID, STICK_ID


def days_ago(n):
    return timezone.now() - datetime.timedelta(days=n)


def b64(byte, size):
    return base64.b64encode(bytes([byte]) * size).decode()


# Material of the sizes the clients produce: 33-byte public key, 64-byte cipher (IV and padded private key), 32-byte
# salt, 64-byte signature.
PUB, CIPHER, SALT, SIG = b64(0x05, 33), b64(0x63, 64), b64(0x73, 32), b64(0x67, 64)
PUB2 = b64(0x06, 33)


class TestPrunePreKeys(APITestCase):
    def setUp(self):
        self.user = make_user('me')
        PreKey.objects.filter(user=self.user).delete()
        ik = IdentityKey.objects.get(user=self.user)
        mk = lambda key_id, **f: PreKey.objects.create(key_id=key_id, public='pk', cipher='c', salt='s', user=self.user, **f)
        self.old_unreferenced = mk(1, used=True, used_at=days_ago(10))
        self.recent = mk(2, used=True, used_at=days_ago(2))
        self.referenced_by_esk = mk(3, used=True, used_at=days_ago(30))
        self.referenced_by_dsk = mk(4, used=True, used_at=days_ago(30))
        self.unstamped = mk(5, used=True, used_at=None)
        self.unused = mk(6)
        EncryptionSenderKey.objects.create(user=self.user, key_id=7, party_id=PARTY_ID, chain_id=0, key='k',
                                           identity_key=ik, pre_key=self.referenced_by_esk)
        other = make_user('other')
        DecryptionSenderKey.objects.create(key='k', stick_id=STICK_ID, of_user=other, for_user=self.user,
                                           identity_key=ik, pre_key=self.referenced_by_dsk)

    def test_dry_run_reports_and_changes_nothing(self):
        result = StickProtocol.prune_pre_keys(older_than_days=7, apply=False)
        self.assertEqual(result, {'stamped': 1, 'candidates': 1, 'deleted': 0})
        self.assertEqual(PreKey.objects.filter(user=self.user).count(), 6)
        self.unstamped.refresh_from_db()
        self.assertIsNone(self.unstamped.used_at)

    def test_apply_deletes_only_old_unreferenced_and_stamps_the_rest(self):
        result = StickProtocol.prune_pre_keys(older_than_days=7, apply=True)
        self.assertEqual(result, {'stamped': 1, 'candidates': 1, 'deleted': 1})
        remaining = set(PreKey.objects.filter(user=self.user).values_list('key_id', flat=True))
        self.assertEqual(remaining, {2, 3, 4, 5, 6})
        self.unstamped.refresh_from_db()
        self.assertIsNotNone(self.unstamped.used_at)
        # The sender keys that referenced PreKeys still do: nothing cascaded.
        self.assertEqual(EncryptionSenderKey.objects.get(key_id=7).pre_key_id, self.referenced_by_esk.id)
        self.assertEqual(DecryptionSenderKey.objects.get(stick_id=STICK_ID).pre_key_id, self.referenced_by_dsk.id)
        # A second run a week later removes the one that was stamped.
        # Eight days on, the stamped one and the one used two days ago have both aged past the grace period.
        later = StickProtocol.prune_pre_keys(older_than_days=7, apply=True, now=timezone.now() + datetime.timedelta(days=8))
        self.assertEqual(later['deleted'], 2)
        self.assertEqual(set(PreKey.objects.filter(user=self.user).values_list('key_id', flat=True)), {3, 4, 6})

    def test_negative_grace_is_refused_everywhere(self):
        with self.assertRaises(ValueError):
            StickProtocol.prune_pre_keys(older_than_days=-1, apply=True)
        self.assertEqual(PreKey.objects.filter(user=self.user).count(), 6)
        with self.assertRaises(CommandError):
            call_command('prune_pre_keys', '--days', '-1', '--apply', stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(PreKey.objects.filter(user=self.user).count(), 6)

    def test_management_command_defaults_to_dry_run(self):
        out = io.StringIO()
        call_command('prune_pre_keys', stdout=out)
        self.assertIn('dry run', out.getvalue())
        self.assertIn('1 prunable, 0 deleted', out.getvalue())
        self.assertEqual(PreKey.objects.filter(user=self.user).count(), 6)
        out = io.StringIO()
        call_command('prune_pre_keys', '--apply', '--days', '7', stdout=out)
        self.assertIn('applied', out.getvalue())
        self.assertIn('1 deleted', out.getvalue())
        self.assertEqual(PreKey.objects.filter(user=self.user).count(), 5)

    def test_sender_key_upload_survives_a_pruned_pre_key(self):
        # The PreKey wrapped this sender key but was pruned before the upload arrived (an unusually late upload).
        other = make_user('late')
        ik = IdentityKey.objects.get(user=other)
        stick_protocol.process_sender_keys({'users_id': ['late'], 'keys': {'late': {
            'pre_key_id': 999, 'identity_key_id': ik.key_id, 'for_user': 'late', 'key': 'k', 'stick_id': STICK_ID}}}, self.user)
        dsk = DecryptionSenderKey.objects.get(of_user=self.user, for_user=other)
        self.assertIsNone(dsk.pre_key)
        stick_protocol.process_sender_key({'pre_key_id': 999, 'identity_key_id': ik.key_id, 'for_user': 'late',
                                           'key': 'k2', 'stick_id': PARTY_ID + '1'}, self.user)
        self.assertEqual(DecryptionSenderKey.objects.filter(of_user=self.user, for_user=other).count(), 2)


class TestRotationsAndLows(APITestCase):
    def setUp(self):
        self.user = make_user('me')
        self.user.set_password(TEST_PASSWORD_HASH)
        self.user.save()

    def rotate_ik(self, key_id, public):
        stick_protocol.update_active_ik({'id': key_id, 'public': public, 'cipher': CIPHER, 'salt': SALT, 'timestamp': '2'}, self.user)

    def active_ik_ids(self):
        return list(IdentityKey.objects.filter(user=self.user, active=True).values_list('key_id', flat=True))

    def test_rotation_leaves_exactly_one_active_key_and_retries_are_idempotent(self):
        self.rotate_ik(2, 'ik2')
        self.assertEqual(self.active_ik_ids(), [2])
        self.rotate_ik(2, 'ik2')                # the client retried after a timeout
        self.assertEqual(IdentityKey.objects.filter(user=self.user, key_id=2).count(), 1)
        self.assertEqual(self.active_ik_ids(), [2])
        stick_protocol.update_active_spk({'id': 2, 'public': 'spk2', 'signature': 'g', 'cipher': CIPHER, 'salt': SALT, 'timestamp': '2'}, self.user)
        self.assertEqual(list(SignedPreKey.objects.filter(user=self.user, active=True).values_list('key_id', flat=True)), [2])

    def test_a_late_retry_does_not_reinstate_a_superseded_key(self):
        self.rotate_ik(2, 'ik2')
        self.rotate_ik(3, 'ik3')
        self.rotate_ik(2, 'ik2')                # a delayed retry of the earlier rotation
        self.assertEqual(self.active_ik_ids(), [3])
        self.assertEqual(IdentityKey.objects.get(user=self.user, key_id=2).public, 'ik2')

    def test_a_repeated_key_id_with_other_material_is_a_conflict_and_changes_nothing(self):
        self.rotate_ik(2, 'ik2')
        with self.assertRaises(KeyIdConflict):
            self.rotate_ik(2, 'another-device-ik2')
        self.assertEqual(IdentityKey.objects.get(user=self.user, key_id=2).public, 'ik2')
        self.assertEqual(self.active_ik_ids(), [2])
        with self.assertRaises(KeyIdConflict):
            stick_protocol.update_active_spk({'id': 1, 'public': 'other-spk1', 'signature': 'g', 'cipher': CIPHER, 'salt': SALT, 'timestamp': '2'}, self.user)

    def test_two_active_keys_are_healed_to_the_newest(self):
        # The state the old code could leave when a rotation was interrupted between create and deactivate.
        IdentityKey.objects.create(key_id=2, public='ik2', cipher='c', salt='s', user=self.user, active=True, timestamp='2')
        SignedPreKey.objects.create(key_id=2, public='spk2', signature='g', cipher='c', salt='s', user=self.user, active=True, timestamp='2')
        bundle = stick_protocol.get_pre_key_bundle({'user_id': 'me'})
        self.assertEqual(bundle['identity_key'], 'ik2')
        self.assertEqual(bundle['signed_pre_key'], 'spk2')
        self.assertEqual(IdentityKey.objects.filter(user=self.user, active=True).count(), 1)
        self.assertEqual(SignedPreKey.objects.filter(user=self.user, active=True).count(), 1)

    def test_login_stores_the_one_time_id_it_hands_out(self):
        device = Device.objects.create(user=self.user, device_id='d1', name='phone', chat_id='old')
        result = stick_protocol.verify_password_and_get_keys({'password_hash': TEST_PASSWORD_HASH, 'device_id': 'd1', 'device_name': 'phone'}, self.user)
        self.assertTrue(result['verify'])
        device.refresh_from_db()
        self.assertEqual(str(device.chat_id), str(result['bundle']['one_time_id']))
        self.assertNotEqual(device.chat_id, 'old')

    def test_login_bundle_survives_a_sender_key_whose_pre_key_was_pruned(self):
        ik = IdentityKey.objects.get(user=self.user)
        EncryptionSenderKey.objects.create(user=self.user, key_id=7, party_id=PARTY_ID, chain_id=0, step=1, key='k',
                                           identity_key=ik, pre_key=None)
        Device.objects.create(user=self.user, device_id='d1', name='phone', chat_id='old')
        result = stick_protocol.verify_password_and_get_keys({'password_hash': TEST_PASSWORD_HASH, 'device_id': 'd1', 'device_name': 'phone'}, self.user)
        self.assertTrue(result['verify'])
        self.assertEqual(result['bundle']['sender_keys'][0]['pre_key_id'], None)
        self.assertEqual(result['bundle']['sender_keys'][0]['stick_id'], STICK_ID)

    def test_active_stick_id_without_a_session_is_reported_not_raised(self):
        self.assertEqual(stick_protocol.get_active_stick_id({'party_id': PARTY_ID}, self.user), {'exists': False})
        ik = IdentityKey.objects.get(user=self.user)
        EncryptionSenderKey.objects.create(user=self.user, key_id=7, party_id=PARTY_ID, chain_id=0, step=3, key='k', identity_key=ik)
        self.assertEqual(stick_protocol.get_active_stick_id({'party_id': PARTY_ID}, self.user),
                         {'exists': True, 'stick_id': STICK_ID, 'step': 3})
        login = self.client.post('/api/get-active-stick-id/', {'party_id': 'no-such-party'})
        self.assertIn(login.status_code, (401, 403))   # not logged in here; the view's 404 is covered in the engine tests

    def test_unknown_member_and_user_without_keys_do_not_raise(self):
        Party.objects.create(id=PARTY_ID, user=self.user)
        self.assertEqual(stick_protocol.get_sender_key({'member_id': 'nobody', 'stick_id': STICK_ID}, self.user), {'party_exists': False})
        keyless = User.objects.create(id='keyless', username='keyless', finished_registration=True)
        result = stick_protocol.get_pre_key_bundles(self.user, ['me', 'ghost', 'keyless'])
        self.assertEqual(result['users_id'], ['me'])
        self.assertEqual(set(result['bundles']), {'me'})


class TestBulkAuthorization(APITestCase):
    def setUp(self):
        self.me = make_user('me')
        names = ('stranger', 'conn_out', 'conn_in', 'groupmate', 'invitee', 'inviter', 'blocker', 'party_only', 'group_party')
        self.o = {name: make_user(name) for name in names}
        o = self.o
        self.me.connections.add(o['conn_out'])
        o['conn_in'].connections.add(self.me)
        g = Group.objects.create(id='g1'); self.me.groups.add(g); o['groupmate'].groups.add(g); o['invitee'].invited_groups.add(g)
        g2 = Group.objects.create(id='g2'); o['inviter'].groups.add(g2); self.me.invited_groups.add(g2)
        o['blocker'].blocked.add(self.me); o['blocker'].connections.add(self.me)
        owner = make_user('owner'); owner.connections.add(self.me, o['party_only'])
        self.party = Party.objects.create(user=owner)
        self.party_stick_id = str(self.party.id) + '0'
        # A party built from a group: its members are participants too.
        g3 = Group.objects.create(id='g3'); o['group_party'].groups.add(g3); self.me.groups.add(g3)
        self.group_party = Party.objects.create(user=owner); self.group_party.groups.add(g3)

    def test_bulk_agrees_with_single_without_a_session(self):
        expected = {'stranger': False, 'conn_out': True, 'conn_in': True, 'groupmate': True, 'invitee': True,
                    'inviter': True, 'blocker': False, 'party_only': False, 'group_party': True, 'me': True, 'ghost': False}
        allowed = stick_protocol.is_authorized_for_many(self.me, list(expected))
        for name, ok in expected.items():
            self.assertEqual(name in allowed, ok, name)
            self.assertEqual(stick_protocol.is_authorized_for(self.me, name), ok, name)

    def test_session_admits_party_only_members_and_nobody_else(self):
        allowed = stick_protocol.is_authorized_for_many(self.me, ['party_only', 'stranger', 'blocker'], self.party_stick_id)
        self.assertEqual(allowed, {'party_only'})
        self.assertTrue(stick_protocol.is_authorized_for(self.me, 'party_only', self.party_stick_id))
        # A session the caller is not part of grants nothing.
        outsider = make_user('outsider')
        foreign = str(Party.objects.create(user=outsider).id) + '0'
        self.assertEqual(stick_protocol.is_authorized_for_many(self.me, ['party_only'], foreign), set())
        # A stick id that names nothing grants nothing and raises nothing.
        self.assertEqual(stick_protocol.is_authorized_for_many(self.me, ['party_only'], 'x' * 40), set())

    def test_session_member_ids(self):
        self.assertEqual(stick_protocol.session_member_ids(self.party_stick_id), {'owner', 'me', 'party_only'})
        self.assertEqual(stick_protocol.session_member_ids(str(self.group_party.id) + '0'), {'owner', 'me', 'group_party', 'party_only'})
        # Group stick ids are the 36-character group id plus the chain id, like a party's.
        group = Group.objects.create(id='a' * 36); self.me.groups.add(group); self.o['groupmate'].groups.add(group)
        self.o['invitee'].invited_groups.add(group)
        self.assertEqual(stick_protocol.session_member_ids(group.id + '0'), {'me', 'groupmate'})
        self.assertEqual(stick_protocol.session_member_ids('n' * 36 + '0'), set())
        # Restricted to the ids asked about, the owner included only when asked.
        self.assertEqual(stick_protocol.session_member_ids(self.party_stick_id, among={'party_only', 'stranger'}), {'party_only'})
        self.assertEqual(stick_protocol.session_member_ids(self.party_stick_id, among={'owner', 'me'}), {'owner', 'me'})
        self.assertEqual(stick_protocol.session_member_ids(group.id + '0', among={'groupmate', 'invitee'}), {'groupmate'})

    def test_bulk_query_count_is_bounded(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        many = [make_user('u%02d' % i).id for i in range(30)]
        with CaptureQueriesContext(connection) as queries:
            stick_protocol.is_authorized_for_many(self.me, many + ['conn_out', 'party_only'], self.party_stick_id)
        self.assertLess(len(queries), 16, len(queries))


class TestEngineEndpoints(APITestCase):
    """The engine's part of step 5: request validation (S7), the not-found answer for a missing session (S10)."""

    def setUp(self):
        self.me = make_user('me')
        login_as(self, self.me)

    def test_active_stick_id_without_a_session_is_404(self):
        self.assertEqual(self.client.post('/api/get-active-stick-id/', {'party_id': PARTY_ID}).status_code, 404)
        self.assertEqual(self.client.post('/api/get-active-stick-id/', {'party_id': ''}).status_code, 400)
        ik = IdentityKey.objects.get(user=self.me)
        EncryptionSenderKey.objects.create(user=self.me, key_id=7, party_id=PARTY_ID, chain_id=0, step=3, key='k', identity_key=ik)
        response = self.client.post('/api/get-active-stick-id/', {'party_id': PARTY_ID})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['stick_id'], STICK_ID)
        self.assertEqual(response.data['step'], 3)

    def test_malformed_key_uploads_are_refused_before_anything_is_stored(self):
        good = {'id': 5, 'public': PUB, 'cipher': CIPHER, 'salt': SALT}
        before = PreKey.objects.filter(user=self.me).count()
        bad_bodies = [
            {'pre_keys': 'not a list', 'next_pre_key_id': 6},
            {'pre_keys': [dict(good, public=PUB[:-1])], 'next_pre_key_id': 6},
            {'pre_keys': [dict(good, cipher='not base64!' + CIPHER[11:])], 'next_pre_key_id': 6},
            {'pre_keys': [dict(good, salt=b64(0x78, 33))], 'next_pre_key_id': 6},       # 44 characters, 33 bytes
            {'pre_keys': [dict(good, salt=SALT[:-1] + 'A')], 'next_pre_key_id': 6},    # bad padding
            {'pre_keys': [dict(good, public=PUB + '\n')], 'next_pre_key_id': 6},
            {'pre_keys': [dict(good, id=-1)], 'next_pre_key_id': 6},
            {'pre_keys': [dict(good, id=True)], 'next_pre_key_id': 6},
            {'pre_keys': [dict(good, id=5.9)], 'next_pre_key_id': 6},
            {'pre_keys': [dict(good, id='5.0')], 'next_pre_key_id': 6},
            {'pre_keys': [good], 'next_pre_key_id': 'soon'},
            {'pre_keys': [good]},
            [good],
            'pre_keys',
        ]
        for body in bad_bodies:
            response = self.client.post('/api/upload-pre-keys/', body, format='json')
            self.assertEqual(response.status_code, 400, body)
        # A JSON number too large for a float is parsed as infinity; still a 400, not a 500.
        response = self.client.post('/api/upload-pre-keys/', '{"pre_keys": [], "next_pre_key_id": 1e400}', content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(PreKey.objects.filter(user=self.me).count(), before)
        response = self.client.post('/api/upload-pre-keys/', {'pre_keys': [good], 'next_pre_key_id': 6}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PreKey.objects.filter(user=self.me).count(), before + 1)

    def test_malformed_rotations_and_sender_keys_are_refused(self):
        spk = {'id': 2, 'public': PUB, 'signature': SIG, 'cipher': CIPHER, 'salt': SALT, 'timestamp': '1700000000000'}
        self.assertEqual(self.client.post('/api/update-active-spk/', dict(spk, signature='short'), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/update-active-spk/', dict(spk, timestamp='yesterday'), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/update-active-spk/', dict(spk, timestamp='\u00b2'), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/update-active-spk/', [spk], format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/update-active-spk/', spk, format='json').status_code, 200)
        ik = {'id': 2, 'public': PUB, 'cipher': CIPHER, 'salt': SALT, 'timestamp': 1700000000000}
        self.assertEqual(self.client.post('/api/update-active-ik/', dict(ik, public=None), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/update-active-ik/', ik, format='json').status_code, 200)
        self.assertEqual(IdentityKey.objects.filter(user=self.me, active=True).count(), 1)
        # The same id from another device with other material: refused, nothing changes.
        self.assertEqual(self.client.post('/api/update-active-ik/', dict(ik, public=PUB2), format='json').status_code, 409)
        self.assertEqual(IdentityKey.objects.get(user=self.me, key_id=2).public, PUB)
        self.assertEqual(self.client.post('/api/update-active-spk/', dict(spk, public=PUB2), format='json').status_code, 409)

        other = make_user('other')
        sk = {'pre_key_id': 1, 'identity_key_id': 1, 'key': 'k', 'stick_id': STICK_ID, 'for_user': 'other'}
        self.assertEqual(self.client.post('/api/upload-sk/', dict(sk, stick_id='not a stick id'), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-sk/', dict(sk, stick_id=STICK_ID + '\n'), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-sk/', dict(sk, stick_id=STICK_ID[:-1] + '\u0663'), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-sk/', dict(sk, key='k' * 501), format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-sk/', sk, format='json').status_code, 200)
        # A session built from a bundle without a one-time PreKey (exhausted pool) has no pre_key_id: accepted.
        no_pk = {k: v for k, v in sk.items() if k != 'pre_key_id'}
        self.assertEqual(self.client.post('/api/upload-sk/', dict(no_pk, stick_id=STICK_ID[:-1] + '2'), format='json').status_code, 200)
        self.assertEqual(self.client.post('/api/upload-sk/', dict(sk, pre_key_id=None, stick_id=STICK_ID[:-1] + '3'), format='json').status_code, 200)
        self.assertEqual(DecryptionSenderKey.objects.filter(of_user=self.me, pre_key__isnull=True).count(), 2)
        self.assertEqual(self.client.post('/api/upload-sks/', {'users_id': ['other'], 'keys': {'other': dict(sk, pre_key_id='x')}}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-sks/', {'users_id': 'other', 'keys': {}}, format='json').status_code, 400)
        own = {'identity_key_id': 1, 'key': 'k', 'stick_id': STICK_ID[:-1] + '4'}
        self.assertEqual(self.client.post('/api/upload-sks/', {'users_id': ['me'], 'keys': {'me': own}}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-sks/', {'users_id': ['me'], 'keys': {'me': dict(own, id=9)}}, format='json').status_code, 200)
        self.assertEqual(EncryptionSenderKey.objects.filter(user=self.me, key_id=9, pre_key__isnull=True).count(), 1)
        self.assertEqual(self.client.post('/api/fetch-pkbs/', {'users_id': [{'id': 'other'}]}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-standard-sks/', {'stick_id': STICK_ID, 'keys_to_upload': ['x']}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/upload-standard-sks/', {'stick_id': STICK_ID, 'keys_to_upload': {'r': ''}}, format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/get-active-stick-id/', [PARTY_ID], format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/fetch-pkbs/', ['other'], format='json').status_code, 400)
        self.assertEqual(DecryptionSenderKey.objects.filter(of_user=self.me).count(), 3)

    def test_registration_salt_and_local_id_are_checked(self):
        from .test_keys_views import upload_pkb_body
        from .test_access_controls import limited_access
        User.objects.create(username='newcomer', phone='+16501110000', phone_hash='h', finished_registration=False)
        limited_access(self, "+16501110000")
        body = dict(upload_pkb_body, phone='+16501110000')
        salt_field, id_field = 'password_salt', 'local_id'
        for bad in ({salt_field: 'not-base64'}, {salt_field: b64(0x78, 33)}, {id_field: 2 ** 31}):
            self.assertEqual(self.client.post('/api/upload-pkb/', dict(body, **bad), format='json').status_code, 400, bad)

    def test_prune_job_runs_under_the_advisory_lock(self):
        from django.db import connection
        out = io.StringIO()
        call_command('prune_pre_keys_job', '--days', '7', stdout=out)
        self.assertIn('prune_pre_keys dry run', out.getvalue())
        # Lock held by another session (another instance): the job steps aside without touching anything.
        other = connection.copy()
        try:
            with other.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_lock(%s)', [0x5354_4943_4b50_5245])
                out = io.StringIO()
                call_command('prune_pre_keys_job', '--apply', stdout=out)
                self.assertIn('another instance holds the lock', out.getvalue())
                cursor.execute('SELECT pg_advisory_unlock(%s)', [0x5354_4943_4b50_5245])
        finally:
            other.close()

    def test_bundle_target_list_allows_a_large_profile_share_but_not_an_unbounded_one(self):
        from keys import validation
        from rest_framework.exceptions import ValidationError
        validation.id_list_field({'users_id': ['u%d' % i for i in range(5000)]}, 'users_id')
        with self.assertRaises(ValidationError):
            validation.id_list_field({'users_id': ['u%d' % i for i in range(5001)]}, 'users_id')
        with self.assertRaises(ValidationError):
            validation.id_list_field({'users_id': ['ok', 7]}, 'users_id')

    def test_authorization_context_still_adds_only_pending_requests(self):
        from keys.protocol import is_authorized_for
        from notifications.models import ConnectionRequest
        requested = make_user('requested'); blocker = make_user('blocker'); stranger = make_user('stranger')
        ConnectionRequest.objects.create(from_user=self.me, to_user=requested)
        ConnectionRequest.objects.create(from_user=self.me, to_user=blocker); blocker.blocked.add(self.me)
        self.assertTrue(is_authorized_for(self.me, 'requested'))
        self.assertFalse(is_authorized_for(self.me, 'blocker'))
        self.assertFalse(is_authorized_for(self.me, 'stranger'))
        self.assertTrue(is_authorized_for(self.me, 'me'))
