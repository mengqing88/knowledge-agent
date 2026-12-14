export interface Material {id:string; paper_id:string; title:string; sha256:string}
export interface Source {
  clause_id:string; block_id:string; quote:string; title:string; page:number; value:string
}
export interface Finding {
  id:string; label:string; kind:'gap'|'resolved'|'conflict'; steps:string[]; evidence:Source[]; eligible:string[]
}
interface Result {status:string; message:string; evidence:Source[]; excerpts?:Source[]}
export interface Reading {manifest:Material[]; answer:Result; day:string; known_at:string}
export interface Bound {
  title:string; page:number; quote:string; start:number; end:number; block_id:string; version_id:string
  bound:'min'|'max'; role:string; city:string; topic:string; cents:number; effective:string
}
export interface PolicyCheck {
  status:'blocked'|'review'|'pass'; truncated:boolean; scope:string
  rules:Bound[]; unparsed:Pick<Bound,'title'|'page'|'quote'>[]
  witnesses:{id:string; kind:string; role:string; city:string; topic:string; low:Bound; high:Bound; reason:string}[]
}
export interface Strategy {
  strategy:string; fingerprint:string; matched:number; wins:number; losses:number; base:number; candidate:number
  enabled:boolean; eligible:boolean; active:boolean; note:string; recommendation:string; reasons:Record<string,number>
}
interface Report {
  ci?:PolicyCheck
  findings:Finding[]; probes:{question:string; status:string; answer:string; previous?:string}[]
  stale_quotes:{answer_id:string; question:string; title:string; quote:string}[]
  unanswered:{question:string; count:number}[]; day:string; rules:number
}
export interface Draft {
  id:string; version_id:string; title:string; filename:string; effective_on:string; status:string; state:string
  error?:string; fingerprint:string|null; decision:{note?:string}
  report:Report & {scanned:number; counts:Record<string,number>
    changes:{answer_id:string; question:string; status:string; before:Result; after:Result; previous:string[]}[]}
}
export interface Publication {
  id:string; paper_id:string; version_id:string; previous_id:string|null; recorded_at:string
  effective_on:string; action:string; note:string; can_rollback:boolean
}
export interface Workspace {
  today:string; known_at:string; admin:boolean; documents:Material[]
  edges:{paper_id:string; title:string; page:number; quote:string; claim:string; question:string
         answer_id:string; claim_id:string; block_id:string; version_id:string; current:boolean}[]
  events:Publication[]; drafts:Draft[]
  audit:{id:string; report:Report; decisions:Record<string,{note:string;clause_id:string}>; stale:boolean}|null
}
export interface Dispatch {
  route:'local'|'fast'|'full'|'cache'|'clarify'; calls:number; plan_id:string; history:number; risk:boolean; busy:boolean
  cached?:{answer_id:string; text:string; source:Source; hit:boolean; question:string}
  clarification?:{prompt:string; choices:{label:string; question:string}[]}
  strategy_active?:boolean
  prior_issue:boolean; local:Result; cost_limit:number|null; run_id?:string; status?:string
}
