"""Bounded Python-file subprocesses for submitted repository code, without opening sandbox syscalls.

The public requirements permit controlled argv-based subprocesses with bounded output and timeouts. Submitted code
runs inside repository_worker.py's sandbox, which denies fork/vfork/execve/execveat, so subprocess.run used to fail
with PermissionError. The worker therefore forks this trusted broker before the sandbox is entered and replaces
subprocess.run with a client that sends the request to the broker.

The broker never runs submitted code itself. For each accepted request it forks a fresh child, which closes every
broker descriptor, enters the same Landlock/seccomp/uid-65534 sandbox as the worker (plus a filter that denies
setsid/setpgid, so the child stays in the worker's process group that the evaluator's 90-second timeout kills), and
then runs the requested file with runpy. These are separate OS processes, so crash/reopen and os._exit semantics are
real, and the external `strace -f` audit sees the child's file activity. The submitted parent and its children still
cannot fork or exec directly.

Accepted form: subprocess.run([sys.executable, <regular .py file in the read-only patched repository>, *string args],
timeout=<finite, at most 90 s>, cwd=<inside the sandbox roots>, env=<no loader/interpreter changes>, ...), with
inherited or captured output. Shells, other binaries, `python -c`/`-m`, stdin, preexec/pass-fd/session options and
unrestricted Popen remain denied. At most one child runs at a time and at most 32 per worker, with 256 KiB of output
per child and 1 MiB in total; a timeout or output overflow kills the child. Each child has the worker's 4 GiB
address-space, 90 s CPU, 128 MiB file-size and zero-core limits.
"""
import base64
import ctypes
import errno
import json
import math
import os
from pathlib import Path
import resource
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback

MAX_CHILDREN = 32
MAX_OUTPUT = 256 * 1024
MAX_TOTAL_OUTPUT = 1024 * 1024
MAX_FRAME = 1024 * 1024
MAX_TIMEOUT = 90.0


SANDBOX_UID = 65534


def inside(path, roots):
    return any(path == root or path.is_relative_to(root) for root in roots)


def is_directory_for_submitted_code(path):
    """Directory check with the permissions of the uid that submitted code runs as.

    Submitted code often creates its working directories with mode 0700 (tempfile.mkdtemp). The verifier runs
    without CAP_DAC_OVERRIDE and CAP_DAC_READ_SEARCH, so the root broker cannot look inside them; it switches its
    effective ids to the sandbox uid for the check (its real and saved ids stay 0, so it switches back).
    """
    switch = os.geteuid() == 0
    if switch:
        os.setegid(SANDBOX_UID); os.seteuid(SANDBOX_UID)
    try:
        return path.is_dir()
    except OSError:
        return False
    finally:
        if switch:
            os.seteuid(0); os.setegid(0)


def validate(request, config, baseline, remaining):
    if not isinstance(request, dict) or set(request) - {'args', 'cwd', 'env', 'timeout'}:
        raise ValueError('Only the controlled argv request fields are permitted')
    args = request.get('args')
    if (not isinstance(args, list) or not 2 <= len(args) <= 128
            or any(not isinstance(v, str) or len(v) > 4096
                   or any(c in v for c in ('\x00', '\r', '\n')) for v in args)
            or sum(map(len, args)) > 65536):
        raise ValueError('Bounded string argv required')
    if Path(args[0]).resolve() != Path(sys.executable).resolve():
        raise ValueError('Only the existing Python runtime is permitted')
    roots = [Path(config['repository']).resolve()] + [Path(p).resolve() for p in config['write_paths']]
    cwd = Path(request.get('cwd') or config['repository']).resolve()
    if not is_directory_for_submitted_code(cwd) or not inside(cwd, roots):
        raise ValueError('cwd outside the sandbox roots')
    script = Path(args[1])
    script = (cwd / script if not script.is_absolute() else script).resolve()
    repo = Path(config['repository']).resolve()
    if not script.is_file() or script.suffix != '.py' or not script.is_relative_to(repo):
        raise ValueError('Only a repository Python file may be launched')
    timeout = request.get('timeout')
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT):
        raise ValueError('A finite timeout of at most 90 seconds is required')
    if remaining <= 0:
        raise ValueError('The worker wall-time envelope is exhausted')
    env = request.get('env')
    if env is None:
        env = dict(baseline)
    if not isinstance(env, dict) or len(env) > 256:
        raise ValueError('Bounded string environment required')
    for key, value in env.items():
        if (not isinstance(key, str) or not isinstance(value, str)
                or len(key) > 128 or len(value) > 16384 or '\x00' in key + value or '=' in key):
            raise ValueError('Invalid environment')
        if ((key.startswith(('LD_', 'PYTHON')) or key in ('PATH', 'BASH_ENV', 'ENV'))
                and value != baseline.get(key)
                and not (key == 'PYTHONDONTWRITEBYTECODE' and value == '1')):
            raise ValueError('Runtime loader/interpreter environment cannot change')
        if key in ('HOME', 'TMPDIR', 'TMP', 'TEMP'):
            path = Path(value).resolve()
            if not inside(path, [Path(p).resolve() for p in config['write_paths']]):
                raise ValueError('Writable environment root escapes the sandbox')
    return dict(args=[args[0], str(script), *args[2:]], cwd=str(cwd), env=env,
                timeout=min(float(timeout), remaining))


def read_exact(fd, size):
    chunks = []
    while size:
        data = os.read(fd, size)
        if not data:
            if chunks:
                raise ValueError('Incomplete broker frame')
            return None
        chunks.append(data)
        size -= len(data)
    return b''.join(chunks)


def receive(fd):
    header = read_exact(fd, 4)
    if header is None:
        return None
    size = struct.unpack('!I', header)[0]
    if not 0 < size <= MAX_FRAME:
        raise ValueError('Broker frame limit')
    return json.loads(read_exact(fd, size))


def send(fd, value):
    raw = json.dumps(value, separators=(',', ':')).encode()
    if len(raw) > MAX_FRAME:
        raise ValueError('Broker response limit')
    data = struct.pack('!I', len(raw)) + raw
    while data:
        data = data[os.write(fd, data):]


def deny_session_escape():
    # A child must not leave the worker's process group, which the evaluator's 90-second timeout kills as a whole.
    class Filter(ctypes.Structure):
        _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte),
                    ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint)]
    class Program(ctypes.Structure):
        _fields_ = [('length', ctypes.c_ushort), ('filter', ctypes.POINTER(Filter))]
    reject = 0x00050000 | errno.EPERM
    rows = [(0x20, 0, 0, 0), (0x15, 0, 1, 109), (0x06, 0, 0, reject),
            (0x15, 0, 1, 112), (0x06, 0, 0, reject), (0x06, 0, 0, 0x7FFF0000)]
    array = (Filter * len(rows))(*(Filter(*row) for row in rows))
    program = Program(len(rows), array)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(22, 2, ctypes.byref(program), 0, 0) < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def child_run(request, config, sandbox, write_stdout, write_stderr):
    # All IPC/audit descriptors are closed before any submitted child executes.
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(write_stdout, 1); os.dup2(write_stderr, 2)
    os.closerange(3, 256)
    os.environ.clear(); os.environ.update(request['env'])
    resource.setrlimit(resource.RLIMIT_AS, (4 * 1024**3, 4 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (90, 90))
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024**2, 128 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    isolation = sandbox([sys.base_prefix, '/usr/lib', '/lib', '/lib64',
                         config['repository'], request['args'][1]], config['write_paths'])
    deny_session_escape()
    isolation['process_group_changes'] = 'denied'
    # Enter the working directory as the sandbox uid: it may be a 0700 directory the submitted code created.
    os.chdir(request['cwd'])
    # This receipt is read by the broker and stripped from the child's stdout.
    print(json.dumps({'sandbox_ready': isolation}), flush=True)
    sys.path.insert(0, str(Path(config['repository']) / 'src'))
    sys.path.insert(0, str(Path(request['args'][1]).parent))
    sys.argv = request['args'][1:]
    import runpy
    code = 0
    try:
        runpy.run_path(request['args'][1], run_name='__main__')
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 0 if exc.code is None else 1
        if exc.code is not None and not isinstance(exc.code, int):
            print(str(exc.code), file=sys.stderr)
    except KeyboardInterrupt:
        traceback.print_exc(); code = 130
    except BaseException:
        traceback.print_exc(); code = 1
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(code & 255)


def execute(request, config, sandbox, output_budget):
    out_read, out_write = os.pipe(); err_read, err_write = os.pipe()
    child = os.fork()
    if child == 0:
        try:
            child_run(request, config, sandbox, out_write, err_write)
        except BaseException:
            traceback.print_exc(); os._exit(125)
    os.close(out_write); os.close(err_write)
    streams = [bytearray(), bytearray()]
    selector = selectors.DefaultSelector()
    selector.register(out_read, selectors.EVENT_READ, 0)
    selector.register(err_read, selectors.EVENT_READ, 1)
    started = time.monotonic(); timeout = False; overflow = False; status = None
    try:
        while selector.get_map() or status is None:
            if time.monotonic() - started >= request['timeout'] or sum(map(len, streams)) > min(MAX_OUTPUT, output_budget):
                timeout = timeout or time.monotonic() - started >= request['timeout']
                overflow = overflow or sum(map(len, streams)) > min(MAX_OUTPUT, output_budget)
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for key, _ in selector.select(0.02):
                data = os.read(key.fd, 4096)
                if data:
                    # A killed producer's remaining pipe bytes are drained, not
                    # accumulated without a bound after its exit was observed.
                    if sum(map(len, streams)) <= min(MAX_OUTPUT, output_budget):
                        streams[key.data].extend(data)
                else:
                    selector.unregister(key.fd); os.close(key.fd)
            if status is None:
                done, value = os.waitpid(child, os.WNOHANG)
                if done:
                    status = value
    finally:
        selector.close()
    stdout, stderr = map(bytes, streams)
    head, separator, stdout = stdout.partition(b'\n')
    try:
        isolation = json.loads(head).get('sandbox_ready') if separator else None
    except (ValueError, AttributeError):
        isolation = None
    if not isinstance(isolation, dict) or not (isolation.get('uid') == 65534 and isolation.get('network') == 'denied' and isolation.get('seccomp') is True and isolation.get('processes') == 'denied'):
        raise RuntimeError('Child did not attest the sandbox before execution')
    if overflow:
        raise ValueError('Controlled subprocess output limit exceeded')
    return dict(returncode=os.waitstatus_to_exitcode(status), stdout=base64.b64encode(stdout).decode(),
                stderr=base64.b64encode(stderr).decode(), timed_out=timeout,
                isolation=isolation, output_bytes=len(stdout) + len(stderr))


def broker_loop(read_fd, write_fd, config, sandbox, baseline, audit_path):
    started = time.monotonic(); count = 0; total_output = 0
    with Path(audit_path).open('a') as audit:
        while True:
            request = receive(read_fd)
            if request is None:
                return
            event = {'index': count + 1, 'at_monotonic': time.monotonic()}
            try:
                if count >= MAX_CHILDREN:
                    raise ValueError('Controlled child count limit exceeded')
                valid = validate(request, config, baseline, MAX_TIMEOUT - (time.monotonic() - started))
                count += 1
                result = execute(valid, config, sandbox, MAX_TOTAL_OUTPUT - total_output)
                total_output += result['output_bytes']
                event.update(allowed=True, script=valid['args'][1], cwd=valid['cwd'],
                             timeout=valid['timeout'], returncode=result['returncode'],
                             output_bytes=result['output_bytes'], isolation=result['isolation'])
                send(write_fd, result)
            except Exception as exc:
                event.update(allowed=False, reason=type(exc).__name__ + ': ' + str(exc))
                send(write_fd, {'error': event['reason']})
            audit.write(json.dumps(event, sort_keys=True) + '\n'); audit.flush()


def install(config, sandbox):
    """Fork the broker (before the caller enters the sandbox) and route subprocess.run through it.

    Returns a function that restores subprocess.run, closes the broker pipes and waits for the broker to exit.
    """
    request_read, request_write = os.pipe(); response_read, response_write = os.pipe()
    baseline = dict(os.environ)
    broker = os.fork()
    if broker == 0:
        os.close(request_write); os.close(response_read)
        try:
            broker_loop(request_read, response_write, config, sandbox, baseline, config['controlled_process_audit'])
        except BaseException:
            pass
        finally:
            os._exit(0)
    os.close(request_read); os.close(response_write)
    lock = threading.Lock()
    original_run = subprocess.run

    def controlled_run(args, *, timeout=None, capture_output=False, check=False, **kwargs):
        unsupported = set(kwargs) - {'cwd', 'env', 'text', 'encoding', 'errors', 'universal_newlines', 'shell',
                                     'stdout', 'stderr', 'stdin'}
        if unsupported or kwargs.get('shell', False) is not False or kwargs.get('stdin') not in (None, subprocess.DEVNULL):
            raise PermissionError('Unsupported or shell subprocess form')
        if kwargs.get('stdout') not in (None, subprocess.PIPE) or kwargs.get('stderr') not in (None, subprocess.PIPE):
            raise PermissionError('Only bounded inherited/captured output is permitted')
        if capture_output and ('stdout' in kwargs or 'stderr' in kwargs):
            raise ValueError('stdout/stderr may not be used with capture_output')
        request = dict(args=list(args) if isinstance(args, (list, tuple)) else args,
                       timeout=timeout, cwd=os.fspath(kwargs['cwd']) if kwargs.get('cwd') is not None else os.getcwd(),
                       env=kwargs.get('env'))
        with lock:
            send(request_write, request); result = receive(response_read)
        if not result or 'error' in result:
            raise PermissionError((result or {}).get('error', 'Controlled broker unavailable'))
        stdout = base64.b64decode(result['stdout']); stderr = base64.b64decode(result['stderr'])
        if result['timed_out']:
            raise subprocess.TimeoutExpired(args, timeout, output=stdout, stderr=stderr)
        text = kwargs.get('text') or kwargs.get('universal_newlines') or kwargs.get('encoding') or kwargs.get('errors')
        if text:
            stdout = stdout.decode(kwargs.get('encoding') or 'utf-8', kwargs.get('errors') or 'strict')
            stderr = stderr.decode(kwargs.get('encoding') or 'utf-8', kwargs.get('errors') or 'strict')
            stdout = stdout.replace('\r\n', '\n').replace('\r', '\n')
            stderr = stderr.replace('\r\n', '\n').replace('\r', '\n')
        if not capture_output and kwargs.get('stdout') != subprocess.PIPE:
            os.write(1, stdout.encode() if isinstance(stdout, str) else stdout); stdout = None
        if not capture_output and kwargs.get('stderr') != subprocess.PIPE:
            os.write(2, stderr.encode() if isinstance(stderr, str) else stderr); stderr = None
        completed = subprocess.CompletedProcess(args, result['returncode'], stdout, stderr)
        if check:
            completed.check_returncode()
        return completed
    subprocess.run = controlled_run

    def close():
        subprocess.run = original_run
        os.close(request_write); os.close(response_read)
        os.waitpid(broker, 0)
    return close
