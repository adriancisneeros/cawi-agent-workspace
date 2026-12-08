import concurrent.futures
import errno
import io
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from server import Store, Server, Handler, main


class Tests(unittest.TestCase):
    def setUp(self):
        # Keep temporary SQLite files inside the project, including on restricted Windows accounts.
        self.temp = tempfile.TemporaryDirectory(prefix='test-', dir=Path(__file__).parent)
        self.path = Path(self.temp.name) / 'jarvis.sqlite3'
        self.store = Store(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_next_command_matches_button_and_does_not_create(self):
        self.store.add('Terminar video Thriller')
        for text in ['siguiente pendiente', ' SIGUIENTE   PENDIENTE!!! ', 'JARVIS, siguiente pendiente', 'próximo pendiente']:
            self.assertEqual(self.store.command(text), 'Siguiente: ' + self.store.next()['title'])
        self.assertEqual(len(self.store.tasks()), 1)

    def test_duplicates_case_accents_spacing_punctuation(self):
        for title in ['Terminar vídeo Thriller', '  TERMINAR video   thriller ', 'terminar video Thriller!!!']:
            self.store.add(title)
        self.assertEqual(len(self.store.tasks()), 1)

    def test_concurrent_duplicates(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(self.store.add, ['Pendiente idéntico'] * 24))
        self.assertEqual(len(self.store.tasks()), 1)

    def test_persistence_new_instance(self):
        self.store.add('Uno')
        self.store.add('Dos')
        self.store.complete(self.store.next()['id'])
        reopened = Store(self.path)
        self.assertEqual(reopened.tasks(), self.store.tasks())
        self.assertEqual(reopened.next()['title'], 'Dos')

    def test_completed_not_duplicated(self):
        self.store.add('Uno')
        self.store.complete(self.store.next()['id'])
        self.store.add('uno')
        self.assertEqual(len(self.store.tasks()), 1)
        self.assertIsNone(self.store.next())

    def test_empty_and_unknown_commands(self):
        self.assertIn('No hay', self.store.command('siguiente pendiente'))
        self.store.command('haz algo desconocido')
        self.assertEqual(self.store.tasks(), [])

    def test_text_creation(self):
        self.store.command('agregar pendiente: Terminar Thriller')
        self.assertEqual(self.store.next()['title'], 'Terminar Thriller')

    def test_invalid_titles(self):
        for title in ['', ' !!! ', None, 'x' * 501]:
            with self.assertRaises(ValueError): self.store.add(title)

    def test_import_roundtrip_dedup(self):
        self.store.add('Uno')
        self.store.merge({'tasks': [{'title': 'UNO'}, {'title':'Dos','done':True}]})
        self.assertEqual(len(self.store.tasks()), 2)
        other = Store(Path(self.temp.name) / 'other.sqlite3')
        other.merge({'tasks': self.store.tasks()})
        self.assertEqual([(x['title'], x['done']) for x in other.tasks()], [('Uno',0),('Dos',1)])

    def test_claude_export_roundtrip_and_duplicates(self):
        backup = {'version': 1, 'pendientes': [
            {'id': 'a', 'titulo': 'Terminar vídeo Thriller', 'hecha': False, 'creada': '2026-10-27T15:00:00Z'},
            {'id': 'b', 'titulo': 'TERMINAR video thriller!!!', 'hecha': False, 'creada': '2026-10-27T15:01:00Z'},
            {'id': 'c', 'titulo': 'Revisar entrega', 'hecha': True, 'creada': '2026-10-27T15:02:00Z'},
        ]}
        self.assertEqual(self.store.merge(backup), 'Importados: 2. Ya existentes/duplicados: 1.')
        self.assertEqual([(t['title'], t['done']) for t in self.store.tasks()], [('Terminar vídeo Thriller', 0), ('Revisar entrega', 1)])
        exported = {'version': 1, 'tasks': self.store.tasks()}
        restored = Store(Path(self.temp.name) / 'claude-roundtrip.sqlite3')
        restored.merge(exported)
        self.assertEqual([(t['title'], t['done']) for t in restored.tasks()], [(t['title'], t['done']) for t in self.store.tasks()])
        self.assertEqual(restored.merge(backup), 'Importados: 0. Ya existentes/duplicados: 3.')
        self.assertEqual(len(restored.tasks()), 2)

    def test_claude_hecha_requires_strict_boolean_atomically(self):
        for invalid in ['false', 'true', 0, 1, None, [], {}]:
            with self.subTest(hecha=invalid), self.assertRaises(ValueError):
                self.store.merge({'version': 1, 'pendientes': [{'titulo': 'Valid first row', 'hecha': False}, {'titulo': 'Invalid second row', 'hecha': invalid}]})
            self.assertEqual(self.store.tasks(), [])
        with self.assertRaises(ValueError):
            self.store.merge({'pendientes': [{'titulo': 'Conflicting status', 'done': False, 'hecha': True}]})
        self.assertEqual(self.store.tasks(), [])

    def test_invalid_import_is_atomic(self):
        with self.assertRaises(ValueError): self.store.merge(['Bien', {'title':None}])
        self.assertEqual(self.store.tasks(), [])

    def test_http_and_restart(self):
        def request(server, path, data=None, token=True, origin=None):
            url = f'http://127.0.0.1:{server.server_port}'
            headers = {'Content-Type': 'application/json'}
            if token: headers['X-Jarvis-Token'] = server.token
            if origin: headers['Origin'] = origin
            req = urllib.request.Request(url + path, data=json.dumps(data).encode() if data is not None else None, headers=headers)
            with urllib.request.urlopen(req) as response:
                return json.load(response)
        def start():
            server = Server(('127.0.0.1', 0), Store(self.path))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            return server, thread
        server, thread = start()
        try:
            self.assertEqual(request(server, '/api/state')['tasks'], [])
            request(server, '/api/action', {'action':'add','title':'Persistencia HTTP'})
            for options in [{'token':False}, {'origin':'https://example.org'}]:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    request(server, '/api/action', {'action':'add','title':'Intruso'}, **options)
                self.assertEqual(error.exception.code,403)
            self.assertEqual(len(request(server, '/api/export')['tasks']),1)
        finally:
            server.shutdown(); server.server_close(); thread.join()

        server, thread = start()
        try:
            self.assertEqual(request(server, '/api/action', {'action':'command','text':'siguiente pendiente'})['message'], 'Siguiente: Persistencia HTTP')
            self.assertEqual(len(request(server, '/api/state')['tasks']),1)
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_single_listener(self):
        server = Server(('127.0.0.1', 0), self.store)
        try:
            with self.assertRaises(OSError):
                Server(('127.0.0.1', server.server_port), self.store)
        finally:
            server.server_close()


    def test_startup_data_permission_error_is_not_port_collision(self):
        with patch('server.Store', side_effect=PermissionError('denied')), patch('server.Server') as start, patch('server.urllib.request.build_opener') as opener, patch('sys.stdout', new_callable=io.StringIO) as output:
            result = main(['--no-browser', '--data', str(self.path)])
        self.assertEqual(result, 1)
        self.assertIn('archivo de datos', output.getvalue())
        self.assertNotIn('puerto está ocupado', output.getvalue())
        start.assert_not_called()
        opener.assert_not_called()

    def test_startup_bind_permission_error_is_not_port_collision(self):
        with patch('server.Store'), patch('server.Server', side_effect=PermissionError(errno.EACCES, 'denied')), patch('server.urllib.request.build_opener') as opener, patch('sys.stdout', new_callable=io.StringIO) as output:
            result = main(['--no-browser', '--data', str(self.path)])
        self.assertEqual(result, 1)
        self.assertIn('No se pudo iniciar el servidor local', output.getvalue())
        self.assertNotIn('puerto está ocupado', output.getvalue())
        opener.assert_not_called()

    def test_expired_token_rejected_before_body_or_action(self):
        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(server_port=8765, token='new-token', store=Mock())
        handler.headers = {'Host': '127.0.0.1:8765', 'Origin': 'http://127.0.0.1:8765', 'X-Jarvis-Token': 'old-token'}
        handler.reply = Mock()
        handler.rfile = Mock()
        handler.do_POST()
        code, result = handler.reply.call_args.args
        self.assertEqual(code, 403)
        self.assertEqual(result['code'], 'session_expired')
        self.assertIs(result['action_executed'], False)
        handler.rfile.read.assert_not_called()
        self.assertEqual(handler.server.store.mock_calls, [])

    def test_foreign_origin_does_not_offer_session_retry(self):
        handler = object.__new__(Handler)
        handler.server = SimpleNamespace(server_port=8765, token='new-token', store=Mock())
        handler.headers = {'Host': '127.0.0.1:8765', 'Origin': 'https://example.org', 'X-Jarvis-Token': 'old-token'}
        handler.reply = Mock()
        handler.rfile = Mock()
        handler.do_POST()
        self.assertEqual(handler.reply.call_args.args[1]['code'], 'request_rejected')
        handler.rfile.read.assert_not_called()
        self.assertEqual(handler.server.store.mock_calls, [])

    def test_session_retry_client_without_network(self):
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync('app.js','utf8');
async function scenario(mode,expectedPosts,success){
 const elements=new Map();
 const element=id=>{if(!elements.has(id)) elements.set(id,{textContent:'',disabled:false,value:'',replaceChildren(){},append(){},addEventListener(){}});return elements.get(id);};
 let stage=false,posts=0,effects=0,gets=0;
 const reply=(status,data)=>({ok:status>=200&&status<300,status,json:async()=>data});
 const sandbox={console,setTimeout,URL,Blob,document:{getElementById:element,querySelectorAll:()=>[],createElement:()=>element('new'),addEventListener(){}},fetch:async(path,options)=>{
  if(!options){gets++;return reply(200,{token:stage&&mode!=='same'?'new-token':'old-token',tasks:[]});}
  posts++;
  if(mode==='network') throw Error('network unavailable');
  if(mode==='success'&&posts===2){assert.equal(options.headers['X-Jarvis-Token'],'new-token');effects++;return reply(200,{tasks:[],message:'Saved'});}
  if(mode==='generic') return reply(403,{code:'request_rejected',action_executed:false,error:'forbidden'});
  if(mode==='unknown') return reply(403,{code:'session_expired',error:'not confirmed rejected'});
  return reply(403,{code:'session_expired',action_executed:false,error:'expired'});
 }};
 vm.createContext(sandbox);vm.runInContext(source,sandbox);await new Promise(setImmediate);stage=true;
 const result=await vm.runInContext("action({action:'add',title:'Task'})",sandbox);
 assert.equal(posts,expectedPosts,mode);assert.equal(result,success,mode);assert.equal(effects,success?1:0,mode);
 if(['generic','unknown','network'].includes(mode))assert.equal(gets,1,mode);
}
(async()=>{await scenario('success',2,true);await scenario('same',1,false);await scenario('always-reject',2,false);await scenario('generic',1,false);await scenario('unknown',1,false);await scenario('network',1,false);console.log('Offline session retry: 6 scenarios passed.');})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run(['node', '-e', script], cwd=Path(__file__).parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('6 scenarios passed', result.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
