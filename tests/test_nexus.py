import io
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


class IsolatedNexusTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp_dir = tempfile.mkdtemp(prefix='nexus_test_')
        cls._db_path = os.path.join(cls._tmp_dir, 'test_nexus.db')
        cls._upload_dir = os.path.join(cls._tmp_dir, 'uploads', 'projects')
        cls._video_dir = os.path.join(cls._tmp_dir, 'videos')
        os.makedirs(cls._upload_dir, exist_ok=True)
        os.makedirs(cls._video_dir, exist_ok=True)

        # Create dummy shared carousel video to ensure cleanup never deletes shared assets
        with open(os.path.join(cls._video_dir, 'carousel.mp4'), 'wb') as f:
            f.write(b'carousel-video')

        os.environ['NEXUS_DB_PATH'] = cls._db_path
        os.environ['ADMIN_USERNAME'] = 'admin'
        os.environ['ADMIN_PASSWORD'] = 'SuperSecret1234'

        import app as nexus_app
        cls.mod = nexus_app
        cls.app = nexus_app.app
        cls.db = nexus_app.db
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        cls.app.config['UPLOAD_FOLDER'] = cls._upload_dir
        cls.app.config['VIDEO_FOLDER'] = cls._video_dir

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            cls.db.session.remove()
            cls.db.engine.dispose()
        shutil.rmtree(cls._tmp_dir, ignore_errors=True)
        os.environ.pop('NEXUS_DB_PATH', None)

    def setUp(self):
        self.client = self.app.test_client()

    def login_admin(self, username='admin', password='SuperSecret1234', next_url=''):
        url = '/login' + (f'?next={next_url}' if next_url else '')
        return self.client.post(
            url,
            data={'username': username, 'password': password},
            follow_redirects=False
        )

    def logout_admin(self):
        return self.client.get('/logout', follow_redirects=False)


class TestNexusAppAndUI(IsolatedNexusTestCase):
    def test_01_seed_sync_and_subordinate_ordering(self):
        with self.app.app_context():
            TeamMember = self.mod.TeamMember
            members = {m.name: m.order_num for m in TeamMember.query.all()}
            expected = {
                'Denis Trokan': 1,
                'Alessio Tessaris': 2,
                'Martina Anese': 3,
                'Pietro Dean': 4,
                'Elia Covi': 2,
                'Daniele Deiana': 3,
                'Raoul Merotto': 4,
                'Alessio Martucci': 5,
                'Enrico Deiana': 3,
                'Luca Dencic': 4,
                'Daniele Tessaris': 5,
            }
            self.assertEqual(members, expected)

            # Verify subordinate order_num affects homepage rendering
            raoul = TeamMember.query.filter_by(name='Raoul Merotto').first()
            elia = TeamMember.query.filter_by(name='Elia Covi').first()
            orig_raoul = raoul.order_num
            raoul.order_num = 0
            self.db.session.commit()
            try:
                resp = self.client.get('/')
                self.assertEqual(resp.status_code, 200)
                html = resp.get_data(as_text=True)
                self.assertLess(html.index('Raoul Merotto'), html.index('Elia Covi'))
            finally:
                raoul.order_num = orig_raoul
                self.db.session.commit()

    def test_02_project_admin_security_and_formatters(self):
        self.login_admin()
        Project = self.mod.Project
        pview = self.mod.admin._views[2]  # ProjectAdminView
        self.assertIsInstance(pview, self.mod.ProjectAdminView)

        with self.app.test_request_context('/'):
            # Unsafe video URL must NOT render clickable href
            bad_proj = Project(
                id=99,
                title='XSS <script>alert(1)</script>',
                short_desc='short',
                long_desc='long',
                status=None,
                status_color='red; background-image:url(https://evil.test/x)',
                video_url='javascript:alert(1)',
                image_paths=' , img1.jpg , ',
            )
            vid_html = str(pview._video_formatter(None, bad_proj, 'video_url'))
            self.assertNotIn('href=', vid_html)
            self.assertIn('URL non sicuro', vid_html)

            # Data/protocol-relative schemes rejected
            for bad_url in ('data:text/html,<h1>x</h1>', '//evil.test/v.mp4', 'vbscript:msgbox(1)'):
                bad_proj.video_url = bad_url
                self.assertNotIn('href=', str(pview._video_formatter(None, bad_proj, 'video_url')))

            # Safe URL is escaped and includes rel="noopener noreferrer"
            bad_proj.video_url = 'https://example.com/demo.mp4?x=1&y="test"'
            safe_vid_html = str(pview._video_formatter(None, bad_proj, 'video_url'))
            self.assertIn('target="_blank"', safe_vid_html)
            self.assertIn('rel="noopener noreferrer"', safe_vid_html)
            self.assertIn('&amp;y=&#34;test&#34;', safe_vid_html)

            # None status renders neutral placeholder, never "None"; CSS injection sanitized
            status_none_html = str(pview._status_formatter(None, bad_proj, 'status'))
            self.assertNotIn('None', status_none_html)
            self.assertIn('—', status_none_html)

            bad_proj.status = 'ACTIVE <img src=x>'
            status_css_html = str(pview._status_formatter(None, bad_proj, 'status'))
            self.assertNotIn('background-image', status_css_html)
            self.assertIn('#7ce7ff', status_css_html)
            self.assertIn('&lt;img src=x&gt;', status_css_html)

            # Valid status color keyword & hex
            bad_proj.status_color = 'magenta'
            self.assertIn('#ff6eb4', str(pview._status_formatter(None, bad_proj, 'status')))
            bad_proj.status_color = '#00f0ff'
            self.assertIn('#00f0ff', str(pview._status_formatter(None, bad_proj, 'status')))

            # Media manager badge filters empty image_paths
            self.assertIn('(1)', str(pview._media_manager_formatter(None, bad_proj, 'media_manager')))

        # ProjectAdminView POST rejects unsafe video_url
        resp = self.client.post(
            '/admin/project/edit/?id=1',
            data={
                'order_num': '1',
                'title': 'LINE FOLLOWING BOT',
                'short_desc': 'Desc',
                'long_desc': 'Long desc',
                'status': 'COMPLETED',
                'status_color': 'yellow',
                'specs': 'RATIO:16:9',
                'video_url': 'javascript:alert(1)',
                'image_paths': 'line_following/img1.jpg, , line_following/img2.png',
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('URL video non valido', html)
        with self.app.app_context():
            p1 = self.db.session.get(Project, 1)
            self.assertNotEqual(p1.video_url, 'javascript:alert(1)')

    def test_03_team_member_hierarchy_validation_and_sync(self):
        self.login_admin()
        TeamMember = self.mod.TeamMember
        tview = self.mod.admin._views[1]
        self.assertIsInstance(tview, self.mod.TeamMemberAdminView)
        ValidationError = self.mod.ValidationError

        with self.app.app_context():
            denis = TeamMember.query.filter_by(name='Denis Trokan').first()
            elia = TeamMember.query.filter_by(name='Elia Covi').first()
            alessio = TeamMember.query.filter_by(name='Alessio Tessaris').first()

            # Direct on_model_change self-management check via model.manager (before flush)
            denis.manager = denis
            with self.assertRaises(ValidationError):
                tview.on_model_change(None, denis, False)
            self.db.session.rollback()

            # Direct on_model_change cycle check (Denis -> Elia -> Denis)
            denis = TeamMember.query.filter_by(name='Denis Trokan').first()
            elia = TeamMember.query.filter_by(name='Elia Covi').first()
            denis.manager = elia
            with self.assertRaises(ValidationError):
                tview.on_model_change(None, denis, False)
            self.db.session.rollback()

            # Test edit_form termination even if a pre-existing DB cycle existed
            denis = TeamMember.query.filter_by(name='Denis Trokan').first()
            elia = TeamMember.query.filter_by(name='Elia Covi').first()
            denis.manager_id = elia.id
            self.db.session.commit()
            try:
                with self.app.test_request_context('/admin/teammember/edit/'):
                    form = tview.edit_form(obj=denis)
                    self.assertIsNotNone(form)
            finally:
                denis.manager_id = None
                self.db.session.commit()

        # Submitting excluded descendant via HTTP POST must NOT silently coerce manager to None!
        with self.app.app_context():
            denis_id = TeamMember.query.filter_by(name='Denis Trokan').first().id
            elia_id = TeamMember.query.filter_by(name='Elia Covi').first().id
            alessio_id = TeamMember.query.filter_by(name='Alessio Tessaris').first().id

        resp = self.client.post(
            f'/admin/teammember/edit/?id={denis_id}',
            data={
                'name': 'Denis Trokan',
                'role': 'Capo Reparto Informatica',
                'department': 'REPARTO INFORMATICA',
                'manager': str(elia_id),
                'order_num': '1',
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Selezione del responsabile non valida', resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(self.db.session.get(TeamMember, denis_id).manager_id)

        # Department sync when manager changes without explicit custom department change
        resp = self.client.post(
            f'/admin/teammember/edit/?id={elia_id}',
            data={
                'name': 'Elia Covi',
                'role': 'Membro Reparto',
                'department': '  REPARTO INFORMATICA  ',
                'manager': str(alessio_id),
                'order_num': '2',
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            elia = self.db.session.get(TeamMember, elia_id)
            self.assertEqual(elia.manager_id, alessio_id)
            self.assertEqual(elia.department, 'REPARTO DESIGN E STRUTTURA')

        # Explicit custom department is preserved when manager changes
        resp = self.client.post(
            f'/admin/teammember/edit/?id={elia_id}',
            data={
                'name': 'Elia Covi',
                'role': 'Membro Reparto',
                'department': '  REPARTO ROBOTICA AI  ',
                'manager': str(denis_id),
                'order_num': '2',
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            elia = self.db.session.get(TeamMember, elia_id)
            self.assertEqual(elia.manager_id, denis_id)
            self.assertEqual(elia.department, 'REPARTO ROBOTICA AI')
            # Restore Elia to REPARTO INFORMATICA
            elia.department = 'REPARTO INFORMATICA'
            self.db.session.commit()

        # Renaming leader department cascades to subordinates sharing old dept, not custom ones
        with self.app.app_context():
            martucci = TeamMember.query.filter_by(name='Alessio Martucci').first()
            martucci.department = 'REPARTO CUSTOM'
            self.db.session.commit()

        resp = self.client.post(
            f'/admin/teammember/edit/?id={denis_id}',
            data={
                'name': 'Denis Trokan',
                'role': 'Capo Reparto Informatica',
                'department': '  REPARTO SOFTWARE  ',
                'manager': '__None',
                'order_num': '1',
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(TeamMember.query.filter_by(name='Elia Covi').first().department, 'REPARTO SOFTWARE')
            self.assertEqual(TeamMember.query.filter_by(name='Alessio Martucci').first().department, 'REPARTO CUSTOM')

        # Deleting a leader with subordinates must be blocked
        resp = self.client.post(
            '/admin/teammember/delete/',
            data={'id': str(denis_id), 'url': '/admin/teammember/'},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('Impossibile eliminare', html)
        self.assertNotIn('class="alert alert-success', html)
        with self.app.app_context():
            self.assertIsNotNone(self.db.session.get(TeamMember, denis_id))

        # Batch delete on leader must also block and not flash "0 records were successfully deleted"
        resp = self.client.post(
            '/admin/teammember/action/',
            data={'action': 'delete', 'rowid': [str(denis_id)], 'url': '/admin/teammember/'},
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        self.assertIn('Impossibile eliminare', html)
        self.assertNotIn('0 records were successfully deleted', html)

        # Create & delete leaf member works
        resp = self.client.post(
            '/admin/teammember/new/',
            data={
                'name': 'Temp Member',
                'role': 'Tester',
                'department': '   ',
                'manager': str(denis_id),
                'order_num': '9',
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            temp = TeamMember.query.filter_by(name='Temp Member').first()
            self.assertIsNotNone(temp)
            self.assertEqual(temp.department, 'REPARTO SOFTWARE')
            temp_id = temp.id

        resp = self.client.post(
            '/admin/teammember/delete/',
            data={'id': str(temp_id), 'url': '/admin/teammember/'},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(self.db.session.get(TeamMember, temp_id))

    def test_04_media_upload_precedence_overwrite_cleanup_413_and_detail(self):
        self.login_admin()
        Project = self.mod.Project

        # 1. Upload external YouTube URL first
        resp = self.client.post(
            '/admin/upload/3',
            data={
                'action': 'upload_video',
                'video_url': 'https://youtu.be/dQw4w9WgXcQ',
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ', html)

        # Verify /project/3 also embeds YouTube cleanly
        proj_resp = self.client.get('/project/3')
        self.assertEqual(proj_resp.status_code, 200)
        self.assertIn('https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ', proj_resp.get_data(as_text=True))

        # 2. Now upload a video file WHILE external video_url is STILL pre-filled -> file MUST win!
        resp = self.client.post(
            '/admin/upload/3',
            data={
                'action': 'upload_video',
                'video_url': 'https://youtu.be/dQw4w9WgXcQ',
                'video_file': (io.BytesIO(b'fake-mp4-bytes'), '🎥.mp4'),
            },
            content_type='multipart/form-data',
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Video caricato e collegato al progetto!', resp.get_data(as_text=True))
        with self.app.app_context():
            p3 = self.db.session.get(Project, 3)
            self.assertTrue(p3.video_url.startswith('/static/videos/project_3_media_'))
            self.assertTrue(p3.video_url.endswith('.mp4'))
            uploaded_video_path = os.path.join(self._video_dir, os.path.basename(p3.video_url))
            self.assertTrue(os.path.isfile(uploaded_video_path))

        # 3. Remove video -> cleans up orphan file on disk, preserves carousel.mp4
        resp = self.client.post(
            '/admin/upload/3',
            data={'action': 'remove_video'},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(os.path.exists(uploaded_video_path))
        self.assertTrue(os.path.exists(os.path.join(self._video_dir, 'carousel.mp4')))

        # 4. Unsafe video URL rejected
        resp = self.client.post(
            '/admin/upload/3',
            data={'action': 'upload_video', 'video_url': 'javascript:alert(1)'},
            follow_redirects=True,
        )
        self.assertIn('URL video non valido', resp.get_data(as_text=True))

        # 5. Image upload with non-ASCII filename + overwrite same filename
        resp = self.client.post(
            '/admin/upload/3',
            data={
                'action': 'upload_images',
                'image_files': [
                    (io.BytesIO(b'png-v1'), 'foto_test.png'),
                    (io.BytesIO(b'png-unicode'), '你好.png'),
                ],
            },
            content_type='multipart/form-data',
            follow_redirects=True,
        )
        self.assertIn('2 foto caricate con successo!', resp.get_data(as_text=True))
        with self.app.app_context():
            p3 = self.db.session.get(Project, 3)
            imgs = self.mod.parse_image_paths(p3.image_paths)
            self.assertEqual(len(imgs), 2)
            self.assertIn('project_3/foto_test.png', imgs)
            unicode_saved = [i for i in imgs if i != 'project_3/foto_test.png'][0]
            self.assertTrue(unicode_saved.endswith('.png'))

        # Overwrite existing image same filename -> MUST flash success, NOT error!
        resp = self.client.post(
            '/admin/upload/3',
            data={
                'action': 'upload_images',
                'image_files': [(io.BytesIO(b'png-v2'), 'foto_test.png')],
            },
            content_type='multipart/form-data',
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        self.assertIn('1 foto aggiornata con successo!', html)
        self.assertNotIn('Nessuna immagine valida caricata', html)

        # Fake Windows path + non-ASCII filename strips fakepath cleanly
        fake_path_name = self.mod.build_safe_upload_filename(r'C:\fakepath\你好.png', {'png'})
        self.assertIsNotNone(fake_path_name)
        self.assertTrue(fake_path_name.startswith('media_'))
        self.assertNotIn('fakepath', fake_path_name)

        # Verify file overwritten and remove_image cleans up orphan disk file
        saved_disk_path = os.path.join(self._upload_dir, 'project_3', 'foto_test.png')
        with open(saved_disk_path, 'rb') as f:
            self.assertEqual(f.read(), b'png-v2')

        resp = self.client.post(
            '/admin/upload/3',
            data={'action': 'remove_image', 'image_path': 'project_3/foto_test.png'},
            follow_redirects=True,
        )
        self.assertIn('Immagine rimossa dalla galleria.', resp.get_data(as_text=True))
        self.assertFalse(os.path.exists(saved_disk_path))

        # 6. HTTP 413 RequestEntityTooLarge handler
        orig_max = self.app.config['MAX_CONTENT_LENGTH']
        self.app.config['MAX_CONTENT_LENGTH'] = 64
        try:
            resp = self.client.post(
                '/admin/upload/3',
                data={
                    'action': 'upload_images',
                    'image_files': [(io.BytesIO(b'x' * 512), 'big.png')],
                },
                content_type='multipart/form-data',
                follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn('File troppo grande: max 250 MB.', resp.get_data(as_text=True))
        finally:
            self.app.config['MAX_CONTENT_LENGTH'] = orig_max

        # 7. Project detail: <int:project_id>, specs split(':', 1), whitespace image_paths
        self.assertEqual(self.client.get('/project/non-integer').status_code, 404)
        with self.app.app_context():
            p2 = self.db.session.get(Project, 2)
            p2.specs = 'RAPPORTO:16:9|LINK:https://nexus.local:8000/test|CORE:Pi 4'
            p2.image_paths = ' , ball_balancing/img1.jpg , , '
            self.db.session.commit()

        resp = self.client.get('/project/2')
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('16:9', html)
        self.assertIn('https://nexus.local:8000/test', html)
        self.assertEqual(html.count('<figure class="project-media">'), 1)

    def test_05_auth_login_next_validation_and_change_password(self):
        self.logout_admin()

        # Safe local next URL allowed
        resp = self.login_admin(next_url='/admin/project/')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith('/admin/project/'))
        self.logout_admin()

        # Unsafe external / protocol-relative next URLs rejected
        for evil in ('https://evil.com', '//evil.com', '///evil.com', '/\\evil.com', 'javascript:alert(1)', '/logout'):
            resp = self.login_admin(next_url=evil)
            self.assertEqual(resp.status_code, 302)
            self.assertTrue(resp.headers['Location'].endswith('/admin/'), msg=f'Failed for {evil}: {resp.headers["Location"]}')
            self.logout_admin()

        # Non-numeric user_loader safety
        with self.app.app_context():
            self.assertIsNone(self.mod.load_user('not-an-int'))

        # Change password validation (wrong current, short, mismatch, success)
        self.login_admin()
        resp = self.client.post(
            '/admin/change-password',
            data={
                'current_password': 'wrong',
                'new_password': 'NewPassword1234',
                'confirm_password': 'NewPassword1234',
            },
            follow_redirects=True,
        )
        self.assertIn('La password attuale non è corretta.', resp.get_data(as_text=True))

        resp = self.client.post(
            '/admin/change-password',
            data={
                'current_password': 'SuperSecret1234',
                'new_password': 'short',
                'confirm_password': 'short',
            },
            follow_redirects=True,
        )
        self.assertIn('almeno 12 caratteri', resp.get_data(as_text=True))

        resp = self.client.post(
            '/admin/change-password',
            data={
                'current_password': 'SuperSecret1234',
                'new_password': 'NewPassword1234',
                'confirm_password': 'DifferentPassword1234',
            },
            follow_redirects=True,
        )
        self.assertIn('Le due nuove password non coincidono.', resp.get_data(as_text=True))

        resp = self.client.post(
            '/admin/change-password',
            data={
                'current_password': 'SuperSecret1234',
                'new_password': 'NewPassword1234',
                'confirm_password': 'NewPassword1234',
            },
            follow_redirects=True,
        )
        self.assertIn('Password aggiornata con successo.', resp.get_data(as_text=True))

        # Restore original password for remaining tests
        self.client.post(
            '/admin/change-password',
            data={
                'current_password': 'NewPassword1234',
                'new_password': 'SuperSecret1234',
                'confirm_password': 'SuperSecret1234',
            },
            follow_redirects=True,
        )

    def test_06_ui_html_css_localization_and_repo_hygiene(self):
        # Stray patch leftovers must be gone
        self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, 'static', 'js', 'main.js.orig')))
        self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, 'static', 'js', 'main.js.rej')))

        # Unauthenticated pages: /login
        self.logout_admin()
        login_html = self.client.get('/login').get_data(as_text=True)
        self.assertIn('<meta name="color-scheme" content="dark">', login_html)
        self.assertIn('color-scheme: dark', login_html)
        self.assertIn('autocomplete="username"', login_html)
        self.assertIn('autocomplete="current-password"', login_html)
        self.assertIn('pwd-toggle', login_html)
        self.assertIn('mask-composite: intersect', login_html)
        self.assertNotIn('oklch', login_html)

        # Authenticated pages
        self.login_admin()
        dash_html = self.client.get('/admin/').get_data(as_text=True)
        self.assertIn('<meta name="color-scheme" content="dark">', dash_html)
        self.assertIn('color-scheme: dark', dash_html)
        self.assertIn('@supports not (scrollbar-color: auto)', dash_html)
        self.assertIn('prefers-reduced-motion: reduce', dash_html)
        self.assertIn('mask-composite: intersect', dash_html)
        self.assertEqual(dash_html.count('font-awesome.min.css'), 1)
        self.assertIn('href="/admin/"', dash_html)
        self.assertIn('rel="noopener noreferrer"', dash_html)
        self.assertNotIn('gap-2', dash_html)
        self.assertNotIn('bg-dark', dash_html)
        self.assertNotIn('alert-secondary', dash_html)
        self.assertNotIn('oklch', dash_html)

        # Brand must be BEFORE collapse toggler (outside #admin-navbar-collapse)
        self.assertLess(dash_html.index('class="navbar-brand"'), dash_html.index('id="admin-navbar-collapse"'))
        # Home tab renamed to Dashboard
        self.assertRegex(dash_html, r'href="/admin/">\s*Dashboard\s*</a>')

        # List views: localized List (N), filter ops, actions, Select2 & BS4 cleanups
        tm_list_html = self.client.get('/admin/teammember/').get_data(as_text=True)
        self.assertIn('List (', tm_list_html)
        self.assertIn('txt.replace(/^List/, "Elenco")', tm_list_html)
        self.assertIn('Elimina selezionati', tm_list_html)
        self.assertIn('uguale a', tm_list_html)
        self.assertIn('S\\u00ec', tm_list_html)
        self.assertIn('border-collapse: separate', tm_list_html)
        self.assertIn('tbody tr:hover td:first-child', tm_list_html)
        self.assertNotIn('btn-xs', tm_list_html)
        self.assertNotIn('<span class="caret"></span>', tm_list_html)
        self.assertNotIn('.btn-secondary.dropdown-toggle', tm_list_html)

        # Empty search state localized
        empty_html = self.client.get('/admin/teammember/?search=zzzznotfound999').get_data(as_text=True)
        self.assertIn('Nessun elemento presente nella tabella.', empty_html)

        # Upload page unified with navbar, local admin static assets (no CDN FA), neon dropzone, honest video hint
        upload_html = self.client.get('/admin/upload/1').get_data(as_text=True)
        self.assertIn('nexus-navbar', upload_html)
        self.assertIn('cyber-dropzone', upload_html)
        self.assertIn('max 250 MB', upload_html)
        self.assertIn('/admin/static/bootstrap/bootstrap4/css/font-awesome.min.css', upload_html)
        self.assertNotIn('cdnjs.cloudflare.com', upload_html)
        self.assertNotIn('cdn.jsdelivr.net', upload_html)
        self.assertNotIn('fa-images', upload_html)
        self.assertNotIn('background animato', upload_html)
        self.assertNotIn('btn-xs', upload_html)
        self.assertNotIn('alert-secondary', upload_html)
        self.assertNotIn('bg-dark', upload_html)

        # Select2 allowclear scoping & Italian localization markers
        self.assertIn('.select2-container.select2-allowclear .select2-choice abbr', tm_list_html)
        self.assertIn('formatNoMatches', tm_list_html)
        self.assertIn('Modifica elemento', tm_list_html)
        self.assertIn('Elimina elemento', tm_list_html)
        tm_edit_html = self.client.get('/admin/teammember/edit/?id=5').get_data(as_text=True)
        self.assertIn('— Nessuno (Capo Reparto) —', tm_edit_html)

        # Public homepage color-scheme & iframe title
        pub_html = self.client.get('/').get_data(as_text=True)
        self.assertIn('<meta name="color-scheme" content="dark">', pub_html)
        self.assertIn('title="Mappa interattiva della sede Nexus Robotics Team a Trieste"', pub_html)

        # Change password page
        chpwd_html = self.client.get('/admin/change-password').get_data(as_text=True)
        self.assertIn('autocomplete="username"', chpwd_html)
        self.assertIn('autocomplete="current-password"', chpwd_html)
        self.assertIn('autocomplete="new-password"', chpwd_html)
        self.assertIn('name="confirm_password"', chpwd_html)
        self.assertIn('flash-box--success', chpwd_html)
        self.assertIn('flash-box--danger', chpwd_html)

        # Active search & active filter views render .input-group-text and active filter reset
        search_html = self.client.get('/admin/teammember/?search=Denis').get_data(as_text=True)
        self.assertIn('input-group-text', search_html)
        self.assertIn('clear_search_url' if False else 'fa-times', search_html)
        flt_html = self.client.get('/admin/teammember/?flt0_2=REPARTO+DESIGN+E+STRUTTURA').get_data(as_text=True)
        self.assertIn('Reset Filters', flt_html)  # localized by JS to Azzera Filtri
        self.assertIn('Azzera Filtri', flt_html)

        # Validation error HTML preserves .is-invalid and .invalid-feedback
        err_html = self.client.post(
            '/admin/teammember/edit/?id=1',
            data={'name': '', 'role': 'Capo', 'department': 'REPARTO', 'manager': '__None', 'order_num': '1'},
            follow_redirects=True,
        ).get_data(as_text=True)
        self.assertIn('is-invalid', err_html)
        self.assertIn('invalid-feedback', err_html)

        # Project list & edit views render cleanly
        proj_list_html = self.client.get('/admin/project/').get_data(as_text=True)
        self.assertIn('Gestisci Media', proj_list_html)
        self.assertIn('badge-status-pill', proj_list_html)

    def test_07_csrf_end_to_end_flows(self):
        self.logout_admin()
        orig_csrf = self.app.config['WTF_CSRF_ENABLED']
        self.app.config['WTF_CSRF_ENABLED'] = True
        try:
            # Missing CSRF on POST /login must be rejected (400)
            resp = self.client.post('/login', data={'username': 'admin', 'password': 'SuperSecret1234'})
            self.assertEqual(resp.status_code, 400)

            # Extract real CSRF token and authenticate
            login_page = self.client.get('/login').get_data(as_text=True)
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page)
            self.assertIsNotNone(m)
            resp = self.client.post(
                '/login',
                data={'csrf_token': m.group(1), 'username': 'admin', 'password': 'SuperSecret1234'},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 302)

            # Upload page form with real CSRF token
            up_page = self.client.get('/admin/upload/1').get_data(as_text=True)
            m2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', up_page)
            self.assertIsNotNone(m2)
            resp = self.client.post(
                '/admin/upload/1',
                data={'csrf_token': m2.group(1), 'action': 'upload_video', 'video_url': 'https://example.com/demo.mp4'},
                follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn('Link video esterno aggiornato con successo!', resp.get_data(as_text=True))
        finally:
            self.app.config['WTF_CSRF_ENABLED'] = orig_csrf

    def test_08_production_nexus_db_untouched_and_clean(self):
        # Verify production nexus.db still exists and has clean seeded/expected rows (read-only)
        prod_db = os.path.join(REPO_ROOT, 'nexus.db')
        self.assertTrue(os.path.isfile(prod_db))
        conn = sqlite3.connect(f'file:{prod_db}?mode=ro', uri=True)
        try:
            team_rows = conn.execute('SELECT id, name, order_num, manager_id FROM team_member ORDER BY id').fetchall()
            proj_rows = conn.execute('SELECT id, title, order_num FROM project ORDER BY id').fetchall()
            self.assertEqual(len(team_rows), 11)
            self.assertEqual(len(proj_rows), 3)
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
