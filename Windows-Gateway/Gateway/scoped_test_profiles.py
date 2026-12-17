"""Bounded declarative tests of reviewed Git snapshots.

No generated Python bytecode, imports, shell, filesystem calls, or model tools.
Pure integer tests use an AST interpreter; syntax profile compiles only.
"""
import ast,operator
import parallel_workspace as w
import code_collaboration as c
LIMIT=10**12
BIN={ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul,ast.FloorDiv:operator.floordiv,ast.Mod:operator.mod}
CMP={ast.Eq:operator.eq,ast.NotEq:operator.ne,ast.Lt:operator.lt,ast.LtE:operator.le,ast.Gt:operator.gt,ast.GtE:operator.ge}
def integer(v):
    if type(v) is not int or abs(v)>LIMIT:raise ValueError("Integer budget")
    return v
class Pure:
    def __init__(self,raw,function):
        tree=ast.parse(raw)
        if len(list(ast.walk(tree)))>500 or len(tree.body)!=1 or not isinstance(tree.body[0],ast.FunctionDef):raise ValueError("One pure function required")
        f=tree.body[0];a=f.args
        if f.name!=function or f.decorator_list or f.returns or a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg or a.defaults or len(a.args)>12 or any(x.annotation for x in a.args):raise ValueError("Unsupported function signature")
        self.f=f;self.names=[x.arg for x in a.args]
        allowed=(ast.Module,ast.FunctionDef,ast.arguments,ast.arg,ast.Return,ast.If,ast.IfExp,ast.Assign,ast.Compare,ast.BinOp,ast.UnaryOp,ast.UAdd,ast.USub,ast.Load,ast.Store,ast.Name,ast.Constant,ast.BoolOp,ast.And,ast.Or,ast.Not,*BIN,*CMP)
        if any(not isinstance(x,allowed) for x in ast.walk(tree)):raise ValueError("Unsupported operation")
        if any(isinstance(x,ast.Constant) and (type(x.value) is not int or abs(x.value)>LIMIT) for x in ast.walk(tree)):raise ValueError("Only bounded integer constants")
    def evaluate(self,args):
        if not isinstance(args,list) or len(args)!=len(self.names):raise ValueError("Argument count")
        env=dict(zip(self.names,map(integer,args)));budget=[1000]
        def step():
            budget[0]-=1
            if budget[0]<0:raise ValueError("Evaluation budget")
        def expr(x):
            step()
            if isinstance(x,ast.Constant):return integer(x.value)
            if isinstance(x,ast.Name):return env[x.id]
            if isinstance(x,ast.BinOp):return integer(BIN[type(x.op)](integer(expr(x.left)),integer(expr(x.right))))
            if isinstance(x,ast.UnaryOp):
                v=expr(x.operand)
                if isinstance(x.op,ast.Not):return not v
                return integer(-integer(v) if isinstance(x.op,ast.USub) else integer(v))
            if isinstance(x,ast.IfExp):return expr(x.body if expr(x.test) else x.orelse)
            if isinstance(x,ast.Compare):
                a=expr(x.left)
                for op,b in zip(x.ops,x.comparators):
                    b=expr(b)
                    if not CMP[type(op)](a,b):return False
                    a=b
                return True
            if isinstance(x,ast.BoolOp):
                if isinstance(x.op,ast.And):
                    for v in x.values:
                        if not expr(v):return False
                    return True
                for v in x.values:
                    if expr(v):return True
                return False
            raise ValueError("Expression denied")
        def body(stmts):
            for x in stmts:
                step()
                if isinstance(x,ast.Return):return True,integer(expr(x.value))
                if isinstance(x,ast.If):
                    done,v=body(x.body if expr(x.test) else x.orelse)
                    if done:return True,v
                elif isinstance(x,ast.Assign):
                    if len(x.targets)!=1 or not isinstance(x.targets[0],ast.Name):raise ValueError("Assignment denied")
                    env[x.targets[0].id]=integer(expr(x.value))
                else:raise ValueError("Statement denied")
            return False,None
        ok,v=body(self.f.body)
        if not ok:raise ValueError("No return")
        return v
class Tests:
    def __init__(self,ws=None):self.ws=ws if ws is not None else w.Workspaces()
    def run(self,project,lane,base,profile,cases):
        c.ident(project);w.oid(base)
        if lane is not None:c.ident(lane)
        if profile not in ("python_syntax","pure_integer"):raise ValueError("Unknown fixed profile")
        if not isinstance(cases,list) or len(cases)>64:raise ValueError("Case budget")
        cwd=self.ws.main(project) if lane is None else self.ws.lane(project,lane)
        lock=self.ws.lock(project) if lane is None else self.ws.lane_lock(project,lane)
        with lock:
            self.ws.clean(cwd)
            if self.ws.head(cwd)!=base:raise ValueError("Stale tested commit")
            files=self.ws.files(cwd);results=[]
            def source(path):
                if path not in files or not path.endswith(".py"):raise ValueError("Untracked Python source")
                raw=c.safe(cwd/w.allowed(path),True,True).read_bytes()
                if w.sha(raw)!=files[path]:raise ValueError("Source changed")
                return raw
            if profile=="python_syntax":
                if cases:raise ValueError("Syntax profile takes no cases")
                for path in sorted(files):
                    if path.endswith(".py"):
                        try:compile(source(path),path,"exec",dont_inherit=True);ok=True
                        except (SyntaxError,ValueError):ok=False
                        results.append({"path":path,"ok":ok})
            else:
                if not cases:raise ValueError("Cases required")
                cache={}
                for at,case in enumerate(cases):
                    if not isinstance(case,dict) or set(case)!={"path","function","args","expected"}:raise ValueError("Invalid test case")
                    path=case["path"];function=case["function"];expected=integer(case["expected"])
                    try:
                        k=(path,function)
                        if k not in cache:cache[k]=Pure(source(path),function)
                        value=cache[k].evaluate(case["args"])
                        results.append({"case":at,"path":path,"ok":value==expected,"actual":value})
                    except (ValueError,TypeError,KeyError,ArithmeticError,SyntaxError):results.append({"case":at,"path":path,"ok":False,"error":"test_rejected"})
            self.ws.clean(cwd)
            if self.ws.head(cwd)!=base or self.ws.files(cwd)!=files:raise RuntimeError("Test snapshot changed")
            return {"project":project,"lane":lane,"head":base,"profile":profile,"ok":bool(results) and all(x["ok"] for x in results),"passed":sum(x["ok"] for x in results),"tests":len(results),"results":results,"files":files,"execution_scope":"ast_only_no_shell"}
