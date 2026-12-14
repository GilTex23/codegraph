"""Request inference must follow a binding rather than a project's naming conventions."""

from codegraph.config import load_config
from codegraph.db import Database
from codegraph.indexer import build


def _links(cfg):
    build(cfg)
    with Database.open_readonly(cfg.db_path) as db:
        return sorted(
            tuple(row)
            for row in db.conn.execute("""
        SELECT s.name,e.dst_name,t.qualified_name,e.confidence
        FROM edges e JOIN nodes s ON s.id=e.src_id LEFT JOIN nodes t ON t.id=e.dst_id
        WHERE e.type='calls_api'""")
        )


def _project(root):
    (root / "app.py").write_text(
        """from fastapi import FastAPI
app=FastAPI()
@app.get("/api/jobs")
def jobs(): pass
@app.post("/api/jobs")
def create(): pass
""",
        encoding="utf-8",
    )
    (root / "client.ts").write_text(
        """export function request<T>(url:string,opts?:RequestInit){
  return fetch('/api'+url,opts)
}
export function attach(input){return {...input,extra:1}}
export function submit(job){return request(job.path,job)}
""",
        encoding="utf-8",
    )
    cfg = load_config(cwd=root)
    cfg.bridge.enabled = True
    cfg.bridge.frontend_api_dir = "client.ts"
    return cfg


def test_context_callback_and_command(tmp_path):
    cfg = _project(tmp_path)
    hooks = tmp_path / "hooks.tsx"
    source = """import {request as http,submit,attach} from './client'
const C=createContext(null)
export function Provider(){
  async function send<T>(path,options){return await http<T>(path,options)}
  const read=useCallback((path,signal)=>send(path,undefined,signal),[])
  const write=(input)=>submit(input)
  return <C.Provider value={{ read, write }} />
}
function useStore(){const store=useContext(C); return store}
export function useQuery(key,load) {
  const {read}=useStore()
  const ref=useRef(load)
  ref.current=load
  return ref.current(read)
}
export function useMutate(){
  const {write}=useStore()
  function run(input){return write(input)}
  return { push: (request)=>run(attach(request)) }
}
"""
    hooks.write_text(source, encoding="utf-8")
    (tmp_path / "view.tsx").write_text(
        """import {useQuery as load,useMutate} from './hooks'
export function Page() {
  const sender=useMutate()
  sender.push({path:'/jobs',method:'POST'})
  return load('queue',(lookup)=>lookup('/jobs'))
}
export function Preview(sender){
  sender.push({path:'/jobs',method:'POST'})
  const read=(key)=>localStorage.getItem(key)
  return read('/jobs')
}
export function Replaced(){
  const sender=useMutate()
  sender.push=console.log
  return sender.push({path:'/jobs',method:'POST'})
}
""",
        encoding="utf-8",
    )
    links = _links(cfg)
    assert links == [
        ("Page", f"{verb} /api/jobs", f"{verb} /api/jobs", "heuristic") for verb in ("GET", "POST")
    ]
    hooks.write_text(source.replace("ref.current=load", "ref.current=other"), encoding="utf-8")
    assert _links(cfg) == links[1:]
    hooks.write_text(source.replace("write(input)", "other(input)"), encoding="utf-8")
    assert _links(cfg) == links[:1]
    hooks.write_text(
        source.replace(
            "return <C.Provider",
            "const alt=<C.Provider value={{ read, write }} />; return <C.Provider",
        ),
        encoding="utf-8",
    )
    assert _links(cfg) == []


def test_generic_await_shadowing_and_manual_override(tmp_path):
    cfg = _project(tmp_path)
    (tmp_path / "view.ts").write_text(
        """import {request} from './client'
export async function page(){return await request<string>('/jobs',{method:'POST'})}
function other(request){ return request('/jobs') }
function shadow(){let request=console.log; request('/jobs')}
function changed(path){path='/elsewhere';return request(path)}
function mistaken(){return changed('/jobs')}
""",
        encoding="utf-8",
    )
    assert _links(cfg) == [("page", "POST /api/jobs", "POST /api/jobs", "heuristic")]
    cfg.bridge.frontend_wrappers = {"request": "get"}
    links = _links(cfg)
    assert ("page", "GET /jobs", "GET /api/jobs", "heuristic") in links
    assert not any("POST" in row[1] for row in links)


def test_one_tree_per_file_and_conflicting_prefixes(tmp_path, monkeypatch):
    from codegraph.indexer import ts_parser

    cfg = _project(tmp_path)
    (tmp_path / "client.ts").write_text(
        """
function one(path){return fetch('/api'+path)}
function two(path){return fetch('/v2'+path)}
export function choose(path){ return flag? one(path):two(path) }
export const get=(path:string)=>fetch('/api'+path)
""",
        encoding="utf-8",
    )
    (tmp_path / "view.ts").write_text(
        """import {get,choose} from './client'
function page(){choose('/jobs');return get('/jobs')}
""",
        encoding="utf-8",
    )
    original = ts_parser.parse_tree
    parses = []

    def count(kind, data):
        parses.append(data)
        return original(kind, data)

    monkeypatch.setattr(ts_parser, "parse_tree", count)
    assert _links(cfg) == [("page", "GET /api/jobs", "GET /api/jobs", "heuristic")]
    assert len(parses) == 2
    assert build(cfg).cached and len(parses) == 2
    (tmp_path / "view.ts").write_text(
        """import {choose} from './client'
function page(){return choose('/jobs')}
""",
        encoding="utf-8",
    )
    assert _links(cfg) == []
    assert len(parses) == 4


def test_named_callback_and_jsx_props(tmp_path):
    cfg = _project(tmp_path)
    (tmp_path / "client.ts").write_text(
        """
export const fetchPath = path => fetch('/api'+path)
export function unrelated(key){return localStorage.getItem(key)}
function nested(){ function unrelated(path){return fetch('/api'+path)} }
export function useLoader(load){return load(fetchPath)}
""",
        encoding="utf-8",
    )
    (tmp_path / "view.tsx").write_text(
        """import {useLoader,unrelated} from './client'
async function loadJobs(reader){return await reader<Job[]>('/jobs')}
function Jobs({read:load}){return load('/jobs')}
function Mixed({read}){return read('/jobs')}
function Page(){
  useLoader(loadJobs)
  unrelated('/jobs')
  return useLoader((reader)=><div>
    <Jobs read={reader}/>
    <Mixed read={reader}/>
    <Mixed read={unrelated}/>
  </div>)
}
""",
        encoding="utf-8",
    )
    assert _links(cfg) == [
        (name, "GET /api/jobs", "GET /api/jobs", "heuristic") for name in ("Jobs", "loadJobs")
    ]
