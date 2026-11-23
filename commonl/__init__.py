#! /usr/bin/python3
#
# Copyright (c) 2017 Intel Corporation
#
# SPDX-License-Identifier: Apache-2.0
#

"""
Common timo infrastructure and code
Command line and logging helpers

.. moduleauthor:: FIXME <fixme@domain.com>

.. admonition:: FIXMEs

  - This is still leaking temporary files (subpython's stdout and
    stderr) when running top level tests.

"""
import argparse
import base64
import bisect
import builtins
import codecs
import collections
import contextlib
import errno
import fnmatch
import functools
import glob
import hashlib
import importlib
import importlib.util
import io
import inspect
import json
import logging
import multiprocessing
import numbers
import operator
import os
import pickle
import random
import re
import signal
import shutil
import socket
import string
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types

import filelock
import requests

import urllib.parse

debug_traces = False

try:
    import keyring
    keyring_available = True
except ImportError as e:
    logging.warning("can't import keyring, functionality disabled")
    keyring_available = False

from . import expr_parser

# filelock is very chatty
#
# Mar 05 13:00:01 ... ttbd[2438170]: INFO[2438170] filelock.acquire():274: Lock 140152041517312 acquired on /var/lib/ttbd/production/cache/socket_gethostbyaddr/lockfile
# Mar 05 13:00:01 ... ttbd[2438170]: INFO[2438170] filelock.release():318: Lock 140152041517312 released on /var/lib/ttbd/production/cache/socket_gethostbyaddr/lockfile
#
# for no good use, so disable that
logging.getLogger("filelock").setLevel(logging.ERROR)

log = logging.getLogger("commonl")

# Ensure compatibility with python versions before 3.7 since older
# versions use re._pattern_type instead of re.Pattern
if sys.version_info.major == 3 and sys.version_info.minor < 7:
    re.Pattern = re._pattern_type

def config_import_file(filename, namespace = "__main__",
                       raise_on_fail = True):
    """Import a Python [configuration] file.

    Any symbol available to the current namespace is available to the
    configuration file.

    :param filename: path and file name to load.

    :param namespace: namespace where to insert the configuration file

    :param bool raise_on_fail: (optional) raise an exception if the
      importing of the config file fails.

    >>> timo.config_import_file("some/path/file.py", "__main__")

    Notes:

    - starting Python 3.14, can't define classes in config files when
      they are later going to be used in *multiprocessing* because
      reasons (https://github.com/python/cpython/issues/132898).

      So if you see the initialization process crashing like::


        INFO[1644833] power.execute_defer_list():4295: power defer list 'defer 1': executing
        Process ForkServerProcess-1:
        Traceback (most recent call last):
        Process ForkServerProcess-2:
          File "/usr/lib64/python3.14/multiprocessing/process.py", line 320, in _bootstrap
            self.run()
            ~~~~~~~~^^
          File "/usr/lib64/python3.14/multiprocessing/process.py", line 108, in run
            self._target(*self._args, **self._kwargs)
            ~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
          File "/usr/lib64/python3.14/concurrent/futures/process.py", line 242, in _process_worker
            call_item = call_queue.get(block=True)
          File "/usr/lib64/python3.14/multiprocessing/queues.py", line 120, in get
            return _ForkingPickler.loads(res)
                   ~~~~~~~~~~~~~~~~~~~~~^^^^^
        AttributeError: module '__mp_main__' has no attribute 'qemu_dummy_plugger_c'

      where *qemu_dummy_plugger_c* was a class defined in the
      configuration file, that's the reason.

      **Fix:** n/a

      **Workaround:** define the class in a module that gets imported

    """

    logging.log(9, "%s: configuration file being loaded", filename)
    try:
        spec = importlib.machinery.SourceFileLoader(namespace, filename)
        # make sure the file's contents are loaded inside the module
        # denoted to by 'namespace'
        spec.exec_module(sys.modules[namespace])
        sys.stdout.flush()
        sys.stderr.flush()
        logging.debug("%s: configuration file imported", filename)
    except Exception as e:	# pylint: disable = W0703
        # throw a wide net to catch any errors in filename
        if debug_traces:
            logging.exception("%s: can't load config file: %s", filename, e)
        else:
            logging.error("%s: can't load config file: %s", filename, e)
        if raise_on_fail:
            raise


class fork_c(multiprocessing.Process):
    """
    Run a function forking using multiprocessing (works in Windows and Linux)

    Builds on multiprocessing.Process to call a function with the
    given arguments. Return value/exceptions are ignored.

    Usage:

    >>> o = fork_c(my_func, arg1, arg2, kwarg1 = 3, kwarg2 = 4)
    >>> o.start()

    """
    def __init__(self, func, *args, **kwargs):

        self.func = func
        self.args = args
        self.kwargs = kwargs
        multiprocessing.Process.__init__(self)


    def run(self):
        self.func(*self.args, **self.kwargs)


class fork_function_c(multiprocessing.Process):
    """
    Run a function forking using multiprocessing (works in Windows and
    Linux) returnin its return value or exception.

    See :class:`thread_function_c` for the same based in threads.

    Builds on multiprocessing.Process to call a function with the
    given arguments and passing the return value / exception to the
    parent it via a Pipe.

    This is different than :class:`fork_c` in that it consumes less
    resources, since two pipes are not created.

    Usage:

    >>> o = fork_c(my_func, arg1, arg2, kwarg1 = 3, kwarg2 = 4)
    >>> o.start()
    >>> o.join()
    >>> r, e, tb = o.result()

    """
    def __init__(self, func, *args, **kwargs):

        self.target = func
        self.args = args
        self.kwargs = kwargs
        self._parent_connection, self._child_connection = multiprocessing.Pipe()
        multiprocessing.Process.__init__(self)


    def run(self):
        try:
            r = self.target(*self.args, **self.kwargs)
            # done, return the retval -- limits what we can send to
            # pickable stuff
            self._child_connection.send(( r, None, None ))
        except Exception as e:
            # exception, send no return value but the exception information
            tb = traceback.format_exc()
            self._child_connection.send(( None, e, tb))


    def result(self):
        # FIXME we need a way to raise exceptions keeping the info around
        if self._parent_connection.poll():
            r, e, tb = self._parent_connection.recv()
            return ( r, e, tb )
        return None, None, None


    def exception(self):
        if self._parent_connection.poll():
            _r, e, tb = self._parent_connection.recv()
            return ( e, tb )
        return ( None, None )


    def retval(self):
        if self._parent_connection.poll():
            r, _e, _tb = self._parent_connection.recv()
            return r
        return None



def json_serialize(o):
    """
    Cheap and dirty JSON serialize helper for types JSON can't encode

    Usage:

    >>> json.dump(something, sys.stdout, default = commonl.json_serialize)


    :param o: object

    :returns: same object, but in a format JSON can serialize; for now it just converts:
      - sets to lists
      - bytes to strings
    """
    if isinstance(o, set):
        return list(o)
    elif isinstance(o, bytes):
        return str(o)
    return o



def processes_guess(factor: int):
    """Very simple parallelization count adjuster

    This is meant to be passed to something as
    *concurrent.futures.ProcessPoolExecutor*:

    >>> paralellization_factor = -4
    >>> processes = commonl.processes_guess(paralellization_factor)
    >>> concurrent.futures.ProcessPoolExecutor(processes)

    :param int factor: parallelization factor:

      - positive: absolute number of threads to use; use *1* to
        serialize.

      - 0: get the best value for a CPU intensive workload; this
        returns the amount of CPUs in the system.

      - < 0: get the best value for an IO intensive workload, where we
        can do N IO operations / CPU.

    """
    if factor == 0:
        factor = int(os.environ.get("THREADS_GUESS", 0))
    if factor > 0:
        return factor
    if factor == 0:
        # factor for a CPU intensive workload
        return multiprocessing.cpu_count()
    # factor is negative; the absolute value is the intesiveness of
    # the IO vs CPU, so how many IO we can run in parallel for each CPU
    return -factor * multiprocessing.cpu_count()



class Process(fork_c):	# COMPAT
    pass



class thread_function_c(threading.Thread):
    """
    Run a function in a thread (works in Windows and Linux)
    returnin its return value or exception.

    See :class:`fork_function_c` for the same based in processes.

    Usage:

    >>> o = thread_function_c(my_func, arg1, arg2, kwarg1 = 3, kwarg2 = 4)
    >>> o.start()
    >>> o.join()
    >>> r, e, tb = o.result()

    """
    def __init__(self, func, *args, **kwargs):

        self.target = func
        self.args = args
        self.kwargs = kwargs
        # force it like this so result()/exception()/retval() fail if
        # not joined
        self.r = None
        threading.Thread.__init__(self)


    def run(self):
        try:
            r = self.target(*self.args, **self.kwargs)
            self.r = ( r, None, None )
        except Exception as e:
            # exception, send no return value but the exception information
            tb = traceback.format_exc()
            self.r = ( None, e, tb )


    def result(self):
        return self.r


    def exception(self):
        return self.r[1], self.r[2]


    def retval(self):
        return self.r[0]



def format_dict_as_str(d: dict, separator: str = ' ') -> str:
    """
    Format a dictionary as a string of K:V separated by *separator*

    :param dict d: input dictionary; keys and values need to be
      representable as string

      **WARNING!** keep it small

    :param str separator: (optional, default one space) string used to
      separate each entry in the dictionary in the final string

    :returns str: the formated string
    """
    assert isinstance(d, dict), \
        f"d: expected dict, got {type(d)}"
    assert isinstance(separator, str), \
        f"separator: expected str, got {type(separator)}"
    return separator.join(f"{k}:{v}" for k, v in d.items())



def pickle_debug(root: str, o, logger = logging) -> list:
    """
    Debug helper for pinpointing pickle errors

    This is used by debug code when we are trying to figure out a deep
    dinctionary object that yields pickling errors; it will recursive
    pickle an object and report which field caused the issue, as a
    logged error message and as a list of strings naming those fields.

    :param str root: name of the namespace for reporting (eg; name of
      the variable *o*, so paths of a dictionary with fields a, b and
      c would be *o.a*, *o.b*, *o.c*)

    :param o: object to pickle

    :param logger: logger object to use to report; if *None*, no
      logging will be done

    :returns list[str]: list of paths that fail to pickle

    eg:

    >>> pickled_paths = commonl.pickle_debug("somevariable", somevariable)

    """
    r = []
    if isinstance(o, collections.abc.Mapping):
        d = o
    else:
        d = getattr(o, "__dict__", {})
    for k, v in d.items():
        path = root + "." + str(k)
        try:
            # note we don't dig inside some classes, like Files --
            # this allows us to test easily in
            # ../tests/test_commonl_pickle_debug.py
            if not isinstance(v, io.TextIOWrapper) \
               and hasattr(v, "__dict__"):
                r += pickle_debug(path, v)
            else:
                # we ignore the result, want to see if it fails
                _ = pickle.dumps(v)
        except Exception as e:
            if 'cannot pickle' in str(e) and logger != None:
                logger.error(f"{path}: pickling failure at {k}: {v} ({e})")
            r.append(path)
    return r


def local_ip_addrs():
    '''
    Report the local IP addresses (except local and multicast)

    :returns list[str]: list of IP address, sorted alphabetically
    '''
    import pyroute2	# lazy import, only when needed
    import ipaddress
    ips = set()
    for _iface_name, data in pyroute2.IPDB().items():
        for ip_addr, _netmask in data.get('ipaddr', []):
            ip = ipaddress.ip_address(ip_addr)
            if ip.is_loopback or ip.is_multicast:
                continue	# can't be used to connect externally
            ips.add(ip_addr)
    return sorted(ips)

_local_ip_addrs_ts = None
_local_ip_addrs_r = None

def local_ip_addrs_cached(timeout_s: int = 10 * 60):
    """
    Cached version of :func:`local_ip_addrs`, since local IPs do
    not change that oftern

    :param int timeout_s: (optional; default 10m) maximum time the
      value is cached before it being refreshed
    """
    global _local_ip_addrs_ts
    global _local_ip_addrs_r
    ts = time.time()
    # for a singleton
    if _local_ip_addrs_ts == None or _local_ip_addrs_ts + timeout_s < ts:
        # no need for a memoization decorator, this is simple enough
        _local_ip_addrs_r = local_ip_addrs()
        _local_ip_addrs_ts = ts
    return _local_ip_addrs_r



class thread_periodical_runner_c(threading.Thread):
    """
    A simple class to run a function periodically

    Extends the threading class interface and also works as a context:

    >>> def myfunc(arg1, arg2, kw1 = True, kw2 = 3):
    >>>     ....
    >>>
    >>> with thread_periodical_runner_c(myfunc, 4, 5, kw1 = False):
    >>>     ....
    >>>     # while this is working, myfunc() is being run every 10 secs
    >>>     ...
    >>> # no more periodic running
    """
    def __init__(self, function, *args, period = 10, **kwargs):
        self.function = function
        self.terminate_event = threading.Event()
        self.terminated_event = threading.Event()
        self.period = period
        self.args = args
        self.kwargs = kwargs
        threading.Thread.__init__(self)


    def run(self):
        while not self.terminate_event.is_set():
            self.function(*self.args, **self.kwargs)
            time.sleep(self.period)
        self.terminated_event.set()


    def stop(self):
        self.terminate_event.set()
        self.terminated_event.wait()


    def __enter__(self):
        self.start()
        return self


    def __exit__(self, *args, **kwargs):
        self.stop()


def path_expand(path_list):
    # Compose the path list
    _list = []
    for _paths in path_list:
        paths = _paths.split(os.pathsep)
        for path in paths:
            if path == "":
                _list = []
            else:
                _list.append(os.path.expanduser(path))
    return _list

def config_import(path_list, file_regex, namespace = "__main__",
                  raise_on_fail = True, imported_files = None):
    """Import Python [configuration] files that match file_regex in any of
    the list of given paths into the given namespace.

    Any symbol available to the current namespace is available to the
    configuration file.

    :param paths: list of paths where to import from; each item can be
      a list of colon separated paths and thus the list would be further
      expanded. If an element is the empty list, it removes the
      current list.

    :param file_regex: a compiled regular expression to match the file
      name against.

    :param namespace: namespace where to insert the configuration file

    :param bool raise_on_fail: (optional) raise an exception if the
      importing of the config file fails.

    >>> timo.config_import([ ".config:/etc/config" ],
    >>>                    re.compile("conf[_-].*.py"), "__main__")

    """

    # Compose the path list
    _list = path_expand(path_list)
    paths_done = set()
    # Bring in config files
    # FIXME: expand ~ -> $HOME
    for path in _list:
        abs_path = os.path.abspath(os.path.normpath(path))
        if abs_path in paths_done:
            # Skip what we have done already
            continue
        logging.log(8, "%s: loading configuration files %s",
                    path, file_regex.pattern)
        try:
            if not os.path.isdir(path):
                logging.log(7, "%s: ignoring non-directory", path)
                continue
            for filename in sorted(os.listdir(path)):
                if not file_regex.match(filename):
                    logging.log(6, "%s/%s: ignored", path, filename)
                    continue
                config_file_path = os.path.join(path, filename)
                config_import_file(config_file_path, namespace,
                                   raise_on_fail = raise_on_fail)
                if imported_files != None:
                    imported_files.append(config_file_path)
        except Exception:	# pylint: disable = W0703
            # throw a wide net to catch any errors in filename
            logging.error("%s: can't load config files", path)
            if raise_on_fail:
                raise
        else:
            logging.log(9, "%s: loaded configuration files %s",
                        path, file_regex.pattern)
        paths_done.add(abs_path)

def logging_verbosity_inc(level):
    if level == 0:
        return 0
    if level > logging.DEBUG:
        delta = 10
    else:
        delta = 1
    return level - delta


def logging_short_level_names():
    """
    Set short one/two letter names for logging levels
    """
    logging.addLevelName(50, "C")
    logging.addLevelName(40, "E")
    logging.addLevelName(30, "W")
    logging.addLevelName(20, "I")
    logging.addLevelName(10, "D")
    logging.addLevelName(9, "D2")
    logging.addLevelName(8, "D3")
    logging.addLevelName(7, "D4")
    logging.addLevelName(6, "D5")


def logfile_open(tag, cls = None, delete = True, bufsize = 0,
                 suffix = ".log", who = None, directory = None):
    assert isinstance(tag, str)
    if who == None:
        frame = inspect.stack(0)[1][0]
        who = frame.f_code.co_name + "__%d" % frame.f_lineno
    if tag != "":
        tag += "-"
    if cls != None:
        clstag = cls.__name__ + "."
    else:
        clstag = ''
    # can't use tempfile.NamedTemporaryFile bc then Windows doesn't
    # let us opent it again
    return open(
        os.path.join(
            directory,
            os.path.basename(sys.argv[0]) + "__" + clstag + who + "-" + tag
            + f"{random.randrange(0, 100000):05d}"
            + suffix
        ),
        "w+b",
        bufsize
    )

def argparser_add_aka(ap, name, aka):
    # UGLY, but...
    ap._name_parser_map[aka] = ap._name_parser_map[name]

class _Action_increase_level(argparse.Action):
    def __init__(self, option_strings, dest, default = None, required = False,
                 nargs = None, **kwargs):
        super(_Action_increase_level, self).__init__(
            option_strings, dest, nargs = 0, required = required,
            **kwargs)

    #
    # Python levels are 50, 40, 30, 20, 10 ... (debug) 9 8 7 6 5 ... :)
    def __call__(self, parser, namespace, values, option_string = None):
        if namespace.level == None:
            namespace.level = logging.ERROR
        namespace.level = logging_verbosity_inc(namespace.level)

def log_format_compose(log_format, log_pid,
                       log_time = False, log_time_delta = False):
    if log_pid == True:
        log_format = log_format.replace(
            "%(levelname)s",
            "%(levelname)s[%(process)d]", 1)
    if log_time == True:
        log_format = log_format.replace(
            "%(levelname)s",
            "%(levelname)s/%(asctime)s", 1)
    if log_time_delta == True:
        log_format = log_format.replace(
            "%(levelname)s",
            "%(levelname)s/+%(relativeCreated)dms", 1)
    return log_format

def cmdline_log_options(parser):
    """Initializes a parser with the standard command line options to
    control verbosity when using the logging module

    :param python:argparse.ArgParser parser: command line argument parser

    -v|--verbose to increase verbosity (defaults to print/log errors only)

    Note that after processing the command line options, you need to
    initialize logging with:

    >>> import logging, argparse, timo.core
    >>> arg_parser = argparse.ArgumentParser()
    >>> timo.core.cmdline_log_options(arg_parser)
    >>> args = arg_parser.parse_args()
    >>> logging.basicConfig(format = args.log_format, level = args.level)

    """
    if not isinstance(parser, argparse.ArgumentParser):
        raise TypeError("parser argument has to be an argparse.ArgumentParser")

    parser.add_argument("-v", "--verbose",
                        dest = "level",
                        action = _Action_increase_level, nargs = 0,
                        help = "Increase verbosity")
    parser.add_argument("--log-pid-tid", action = "store_true",
                        default = False,
                        help = "Print PID and TID in the logs")
    parser.add_argument("--log-time", action = "store_true",
                        default = False,
                        help = "Print Date and time in the logs")
    parser.add_argument("--log-time-delta", action = "store_true",
                        default = False,
                        help = "Print relative time in the logs")


def kws_expand(s: str, kws: dict, nest_limit: int = 5):
    """
    Expand a template string with a dictionary

    This is a version of *s % kws* that works recursively and supports
    templates in the keys too.

    Eg:

    >>> kws_expand('a simple %(field)s substitution', dict(field = "field"))
    'a simple field substitution'

    >>> kws_expand('a nested %(nested_field)s substitution',
    ...            dict(nested_field = "field", field = 'nested field'))
    'a nested field substitution'

    >>> kws_expand('a key %(nested_%(key)s_field)s substitution',
    ...            dict(nested_key_field = "%(field)s", field = 'nested field', key = "key"))
    'a key nested field substitution'

    :param str s: templated string to expand; if it contains no
      *%(FIELD)* templates, it won't be templated.

      To include a *%(* chacter sequence that is not expanded, you
      need to double the percentage sign as in *%%(*, understanding
      that for every level of nested templating done you will need to
      double them.

    :param dict kws: Dictionary keyed by strings of values to
      template.

    :param int nest_limit: (optional; default 5) how many iterations
      are done when trying to expand all templates before giving up.

    :raises KeyError: if a template field is not available

      To have missing fields expanded with a default value, pass a
      argument to *kws* a :class:`commonl.dict_missing_c`, a
      dictionary that returns pre-defined strings for missing keys.

    :raises RecursionError: if the nest limit is exceeded

    :return str: string with the template fields expanded
    """
    assert isinstance(s, str), \
        f"s: expected str; got {type(s)}"
    if kws != None:
        assert_dict_key_strings(kws, 'kws')
    assert isinstance(nest_limit, int) and nest_limit >= 1, \
        f"nest_limit: expected int <= 1; got {type(nest_limit)} {nest_limit}"

    if not kws:		# nothing to template
        return s

    # template until there are no %( or we are 86ed
    _s = s
    for _count in range(nest_limit+1):
        try:
            if '%(' not in _s:
                break
            _s = _s % kws
        except KeyError as e:
            # missing key?
            key = e.args[0]
            if '%(' in key:
                # this is a templated key, eg someone did:
                #
                # >>> "this string %(field1.%(field2)s.whatever)s ..."
                #
                # so first make "this string %(field1.VALUE2.whatever)s"
                # and then "this string VALUE3"
                _s = _s.replace(key, key % kws)
                continue
            raise KeyError(
                f"configuration error? missing field '{key}' in "
                f"template string '{s}'") from e
    else:
        raise RecursionError(
            f"configuration error? nest limit is {nest_limit} and"
            f" templates not all resolved for template '{s}'")
    return _s


def mkid(something, l = 10):
    """
    Generate a 10 character base32 ID out of an iterable object

    :param something: anything from which an id has to be generate
      (anything iterable)
    """
    if isinstance(something, str):
        h = hashlib.sha512(something.encode('utf-8'))
    else:
        h = hashlib.sha512(something)
    return base64.b32encode(h.digest())[:l].lower().decode('utf-8', 'ignore')


def trim_trailing(s, trailer):
    """
    Trim *trailer* from the end of *s* (if present) and return it.

    :param str s: string to trim from
    :param str trailer: string to trim
    """
    tl = len(trailer)
    if s[-tl:] == trailer:
        return s[:-tl]
    else:
        return s

def verify_str_safe(s, safe_chars = None, do_raise = True, name = "string"):
    """
    Raise an exception if string contains unsafe chars

    :param str s: string to check
    :param str safe_chars: (optional) list/set of valid chars
      (defaults to ASCII letters, digits, - and _)
    """
    assert isinstance(s, str), \
        f"{name}: got a {type(s)}; expected a string"

    if safe_chars == None:
        safe_chars = set('-_' + string.ascii_letters + string.digits)
    s_set = set(s)
    s_unsafe = s_set - s_set.intersection(safe_chars)
    if not do_raise:
        return not s_unsafe
    assert not s_unsafe, \
        f"{name}: contains invalid characters '{''.join(s_unsafe)}'" \
        f" (valid are: {''.join(sorted(safe_chars))})"
    return None		# keep pylint happy


def name_make_safe(name, safe_chars = None):
    """
    Given a filename, return the same filename will all characters not
    in the set [-_0-9a-zA-Z] replaced with _.

    :param str name: name to make *safe*
    :param set safe_chars: (potional) set of characters that are
      considered safe. Defaults to ASCII letters and digits plus - and
      _.
    """
    if safe_chars == None:
        safe_chars = set('-_' + string.ascii_letters + string.digits)
    # We don't use string.translate()'s deletions because it doesn't
    # take them for Unicode strings.
    r = ""
    for c in name:
        if c not in safe_chars:
            c = '_'
        r += c
    return r


def file_name_make_safe(file_name, extra_chars = ":/"):
    """
    Given a filename, return the same filename will all characters not
    in the set [-_.0-9a-zA-Z] removed.

    This is useful to kinda make a URL into a file name, but it's not
    bidirectional (as it is destructive) and not very fool proof.
    """
    # We don't use string.translate()'s deletions because it doesn't
    # take them for Unicode strings.
    r = ""
    for c in file_name:
        if c in set(extra_chars + string.whitespace):
            continue
        r += c
    return r

def file_touch(file_name):
    """
    Set a file's mtime to current time

    :param str file_name: name of the file whose timestamp is to be modified
    """
    ts = time.time()
    os.utime(file_name, ( ts, ts ))



def file_truncate_from_end(filename: str, max_size: int):
    """
    Truncate the end of a file so it is no larger than *max_size bytes

    :param str: name of file to truncate
    :param int max_size: maximum size it shall have

    Does not work very well with very big files since it just reads to
    memory.
    """
    if os.path.getsize(filename) <= max_size:
        return
    with open(filename, 'rb+') as f:
        f.seek(max_size, os.SEEK_END)
        data = f.read()
        f.seek(0)
        f.write(data)
        f.truncate()



def hash_file(hash_object, filepath, blk_size = 8192):
    """
    Run a the contents of a file though a hash generator.

    :param hash_object: hash object (from :py:mod:`hashlib`)
    :param str filepath: path to the file to feed
    :param int blk_size: read the file in chunks of that size (in bytes)


    >>> import commonl
    >>> import hashlib
    >>> h = hashlib.sha256()
    >>> commonl.hash_file(h, "/etc/passwd")
    >>> h.hexdigest()
    >>> 'f46cc133c72229e45a98020ad322fc150b819263f1b04c51a6e36fe7bdb3a19c'

    """
    assert hasattr(hash_object, "update")
    with open(filepath, 'rb') as f:
        for chunk in iter(lambda: f.read(blk_size), b''):
            hash_object.update(chunk)
    return hash_object


class fs_cache_c():
    """
    Very simple disk-based cache; use with the
    :func:`lru_cache_disk` decorator

    :param type base_type: which type of database implementation to
      use as base; must be a subclass of
      :class:`commonl.fsdb_c`. Otherwise, it automatically determines
      which type to use based on the system's capabilities. Current
      choices are :class:`commonl.fsdb_symlink_c` and
      :class:`commonl.fsdb_file_c`.

    Note this is multiprocess using a file-based lock (ssee
    :module:`filelock`):

    >>> with self.lock():
    >>>    self.get_unlocked()

    """
    def __init__(self, cache_dir, base_type = None):
        self.cache_dir = cache_dir
        # don't call from initialization, only once we start using it
        # in earnest
        self.cache_lockfile = os.path.join(
            self.cache_dir, "lockfile")
        if base_type == None:
            self.fsdb = fsdb_c.create(self.cache_dir)
        else:
            assert issubclass(base_type, fsdb_c)
            self.fsdb = base_type(self.cache_dir)

    def lock(self):
        # implement a timeout for the locks if a file exists in the
        # cache_dir named TIMEOUT that contains a number
        # Hopefully, this will stop a race condition we're seeing in
        # certain acces nodes.
        timeout = -1
        timeout_file = os.path.join(self.cache_dir, "TIMEOUT")
        try:
            with open(timeout_file) as f:
                timeout = float(f.read().strip())
        except FileNotFoundError:
            pass
        return filelock.FileLock(self.cache_lockfile, timeout = timeout)

    def set_unlocked(self, field, value, ex = None):
        """
        Set *value* for field *field* without holding a lock on the cache.

        See :meth:`set` for arguments.
        """
        if ex == None:
            self.fsdb.set(field, pickle.dumps(( time.time(), value )),
                          # the cache are only flat keys, no need to do nesting
                          nested_flat_keyspace = False)
        else:
            self.fsdb.set(field, pickle.dumps(( time.time(), value, ex )),
                          # the cache are only flat keys, no need to do nesting
                          nested_flat_keyspace = False)

    def set(self, field, value, ex = None):
        """
        Set *value* for field *field* holding a lock on the cache.

        :param str field: field name to save
        :param value: value to save (only pickable)
        :param ex: (optional) exception information to save along the
           value.
           This is mainly used by the decorator :func:`lru_disk_cache`
           to store exception information when is the return value of
           the function.
        """
        with self.lock():
            self.set_unlocked(field, value, ex)



    def get_unlocked(self, field: str, default = None, max_age: float = None,
                     include_timestamp: bool = False):
        """
        Return a fields's value (or a default if missing or too old)

        This accesses the database without locking for exclusive access.

        :param default: value to return if missing or too old

        :param float,int max_age: (optional, default None) maximum age
          in seconds. If the record was created longer than this time,
          remove and consider missing, returning *default*.

        :returns tuple: *( value, exception )* or *( timestamp, value,
          exception )* if *include_timestamp* is *True*

          - *timestamp*: when the value has been stored

          - *value*: the value that was stored

          - *ex*: the exception value that was stored (if any, see
            :meth:`set`); this will usually be *None*

        """
        # this get is tricky because we store in the new format ( TIMESTMP,
        # VALUE, [EX]) and if we store eception or not we need to be
        # able to tell while at the same time suporting entries in the
        # old format ( VALUE, EX ) and forcing them being re-generated
        try:
            pickled_string = self.fsdb.get(field)
            if pickled_string == None:
                return ( None, default, None ) if include_timestamp else ( default, None )
            data_tuple = pickle.loads(pickled_string)
            if not isinstance(data_tuple, tuple):
	        # old data format, flush it and regenerate it, or bad
                return ( None, default, None ) if include_timestamp else ( default, None )

            # old format
            #
            # VALUE   EXCEPTION   DISPOSITION
            # None    Data        Valid v1
            # Data    None        Valid v1
            # Data    Data        Invalid
            # None    None        Invalid
            #
            # new format
            #
            # TIMESTAMP  VALUE    EXCEPTION   DISPOSITION
            # float      None     Data        Valid v2
            # float      Data     None        Valid v2
            # float      None     None        Invalid v2
            # float      Data     Data        Invalid v2
            # float      Data                 Valid v2
            # float      None                 Invalid v2 (data can't
            #                                 be None if no exception)
            if len(data_tuple) == 2:
                timestamp, value = data_tuple
                ex = None
                if isinstance(timestamp, float) and value != None:
                    # only valid combination for two fields ( float, Data)
                    pass
                else:
                    # anything else is an invalid value when there are two
                    # fields or an old format that we want to regenerate
                    return ( None, default, None ) if include_timestamp else ( default, None )
                # fallthrough
            elif len(data_tuple) == 3:
                # three fields, new format
                timestamp, value, ex = data_tuple	# see set[_unlocked]()
                if not isinstance(timestamp, float) \
                   or ( value == None and ex == None ) \
                   or ( value != None and ex != None ):
                    # all invalids, regenerate
                    return ( None, default, None ) if include_timestamp else ( default, None )
                # fallthrough
            else:
                logging.error("BUG? DB %s field %s: tuple with %d fields"
                              " vs 2 or 3 expected",
                              self.cache_dir, field, len(data_tuple))
                return ( None, default, None ) if include_timestamp else ( default, None )
        except Exception as e:
            logging.error("BUG? DB %s field %s: exception: %s",
                          self.cache_dir, field, e)
            raise
        if max_age:
            try:
                now = time.time()
                if now - timestamp >= max_age:	# too old, wipe don't
                    # modify the cache, just return the default since
                    # it's a miss -- this way the access is lockless
                    return ( None, default, None ) if include_timestamp else ( default, None )
            except KeyError:
                return ( None, default, None ) if include_timestamp else ( default, None )

        return ( timestamp, value, ex ) if include_timestamp else ( value, ex )



    def get(self, field, default = None, max_age = None,
            include_timestamp: bool = False):
        """
        Get a field's value, locking the database for exclusive access
        see :meth:`get_unlocked`
        This accesses the database without locking for exclusive access.

        :param int max_age: (optional, default none) maximum time in
            seconds this record can have existed.
        """
        with self.lock():
            return self.get_unlocked(field, default, max_age,
                                     include_timestamp)

    # list of files for the cleanup process to
    # leave alone and ignore
    lru_cleanup_ignore = {
        "lockfile",
        "last_cleanup",
        "TIMEOUT",
        "THREAD_LOCAL",
    }

    def lru_cleanup_unlocked(self, max_entries: int,
                             last_cleanup_time_max_s: int = 5):
        """
        Delete the oldest in a list of entries that are used as a cache
        until only *max_entries* are left

        :param int max_entries: maximum number of entries which should be
          left

        :param int last_cleanup_time_max_s: (optional; default 5s)
          maximum number of seconds allowed since last cleanup run
        """
        assert isinstance(max_entries, int) and max_entries > 0

        # caller did this already, but we do in case someone did with
        # the lock held
        last_cleanup_location = os.path.join(self.fsdb.location, "last_cleanup")

        ts_now = time.time()
        try:
            st_info = os.stat(last_cleanup_location)
            last_cleanup_time_s = ts_now - st_info.st_mtime
            # We do not want to cleanup if the last cleanup time is less than 0
            # seconds or less than the time set for last_cleanup_time_max_s
            if last_cleanup_time_s < 0 or last_cleanup_time_s < last_cleanup_time_max_s:
                return
        except FileNotFoundError:
            # there is no last_cleanup tag, so...do cleanup
            ...

        # touch the file to let other threads know we are running cleanup and
        # they don't jump in and cause contention
        with open(last_cleanup_location, "w") as f:
            f.write(str(ts_now))

        timestamp_sorted_list = []
        fields_by_timestamp = collections.defaultdict(set)

        for field in self.fsdb.keys():
            # if one of the files in this list is found,
            # ignore it and move on
            if field in self.lru_cleanup_ignore:
                continue

            try:
                timestamp, _value, _ex = \
                    self.get_unlocked(field, include_timestamp = True)
            except TypeError:
                # this usually means we got a new file
                # (SOMETHING-PID-TID) [from fsdb_c.set()], which we
                # need to ignore--in theory it should not happen -- we
                # clean it up if it is really old. This is the code
                # handling old entries. New creation
                # files have a more distinct name to make them easier
                # to clean/ignore at the fsdb_c.keys() level
                location = os.path.join(self.fsdb.location, field)
                st_info = os.stat(location)
                mtime_age = time.time() - st_info.st_mtime
                if mtime_age > 0 and mtime_age > 30:
                    # there is no way one of these files can be more
                    # than a 30s old, so this means it's a leftover,
                    # let's clean it up. We use logging.error because
                    # fsdb_c.get_unlocked() errors, so we always see
                    # both messages
                    logging.error("WARNING: DB %s field %s: removing dead"
                                  " creation field", self.cache_dir, field)
                    self.fsdb._raw_unlink(location)
                continue
            if timestamp == None:	# old format, wipe
                self.fsdb.set(field, None, nested_flat_keyspace = False)
            else:
                fields_by_timestamp[timestamp].add(field)
                bisect.insort(timestamp_sorted_list, timestamp)


        clean_number = len(timestamp_sorted_list) - max_entries
        if clean_number < 0:
            return
        for timestamp in timestamp_sorted_list[:clean_number]:
            for field in fields_by_timestamp[timestamp]:
                self.fsdb.set(field, None, nested_flat_keyspace = False)

        # updated time stamp after running cleanup
        with open(last_cleanup_location, "w") as f:
            f.write(str(time.time()))



def lru_cache_disk(path, max_age_s, max_entries, key_maker = None,
                   last_cleanup_time_max_s: int = 10,
                   exclude_exceptions = None):
    """Decorator to implement an aged LRU memoize pattern (like
    :python:`functools.lru_cache`) in disk to cache value of functions.

    >>> @commonl.lru_cache_disk(
    >>>      os.path.join(os.path.expanduser("~"),
    >>>                   ".cache", "tcf", "socket_gethostbyname_ex"),
    >>>      10 * 60,	# age this cache after 10min
    >>>      200)       # 200 entries max
    >>> def socket_gethostbyname_ex_cached(*args, **kwargs):
    >>>     return socket.gethostbyname_ex(*args, **kwargs)

    This will cache the value returned by *socket.gethostbyname_ex()*
    (value or exception) for 10minutes across different python
    invocations.

    :param callable key_maker: (optional; default *None*) a function
      used to create the key which will be used for caching.

      >>> def my_key_maker(*args, **kwargs):
      >>>    ...
      >>>    return "KEY"  # str, integer, float

      *KEY* ideally is a string and has to be something that is always
      the same for an object uniquely identifed by *args* and *kwargs*
      over multiple executions in different processes.

    :param list(type) exclude_exceptions: (optional, default *None*)
      list of types that when raised as exceptions will not be cached.

    An exception can be ignored (not cached) if it has an attribute
    *cacheable* set to *False*:

    >>> raise RuntimeError("some error we shall not cache").cacheable = False

    or

    >>> e = RuntimeError("some error we shall not cache")
    >>> e.cacheable = False
    >>> raise e

    You can also exclude exceptions by listing their types in
    *exclude_exceptions*.

    This is useful to ensure transient errors are retried insted of
    cached (which might be valid too based on circumstances).

    *Design notes*

    Lockless reads rely on the fact that the underlying FSDB
    implementation is atomic on the :meth:`commonl.fsdb_c.set`
    operation. By storing the write timestamp with the value, reading
    it also becomes atomic and we can verify it's age and proceed to
    update (taking the lock to balance / expire old entries in the
    cache).

    We write a tuple

    >>> ( time.time(), VALUE )
    >>> ( time.time(), None, Exception-based-instance) # on exception

    This then is pickled, eg:

    >>> pickle.dumps(( time.time(), { "field": 34 } )
    >>> b'\x80\x04\x95\x19\x00\x00\x00\x00\x00\x00\x00GA\xd9h\x0e\xa6p3\xda}\x94\x8c\x05field\x94K"s\x86\x94.'

    Now, since in symlinks we can't have NULL chars and other nasties,
    FSDB will encode this with Quoted Printable characters

    >>> bs = codecs.encode(s, "quopri")
    >>> print(bs)
    >>> b'=80=04=95=19=00=00=00=00=00=00=00GA=D9h=0E=B0W=86=A7}=94=8C=05field=94K"s=\n=86=94.'

    which is then created as the symlink target

    >>> os.symlink(bs, "FIELDNAME")

    ::

       $ ls -l FIELDNAME
       lrwxrwxrwx. 1 inaky inaky 82 Jan 11 11:02 FIELDNAME -> '=80=04=95=19=00=00=00=00=00=00=00GA=D9h=0E=B0W=86=A7}=94=8C=05field=94K"s='$'\n''=86=94.'


    To test scalability in a complex scenario we ran
    tcf.git/ttbd/device-resolver.py on a system loaded with USB
    devices (~300)--this heavily loads the cache and does a lot of
    simultaneous reads.

    While it does many more things, it is a multi-read, and no writes
    once the cache is provisoned. It scales relatively well (previous
    implementation had all accesses --read and write-- locked and was
    fully serializing):

    - 1 instance took ~1s
    - 10 instances took ~2s
    - 20 instances took ~5s
    - 30 instances took ~8s
    - 50 instances took ~13s
    - 100 instances took ~26s
    - 200 instances took ~55s

    """
    if exclude_exceptions != None:
        assert isinstance(exclude_exceptions, collections.abc.Iterable)
        for exception_t in exclude_exceptions:
            assert isinstance(exception_t, type), \
                f"{exception_t}: expected a type, got a {type(exception_t)}"

    def _lru_cache_disk(fn):
        makedirs_p(path, reason = "cache for lru_cache_disk")
        # need to use files so we can contain pickle stuff
        fn.cache = fs_cache_c(path, base_type = fsdb_file_c)
        # last cleanup call time for THIS THREAD -- if this turns out
        # to be too old, we'll call the filesystem one to check if we
        # have to do a cleanup; this speeds up significantly when
        # there are a lot of cache misses, since it avoids going to the FS.
        fn.last_cleanup_ts = 0
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            # can't use hash() because it is not stable across runs,
            # so use mkid()
            #
            # NEVER EVER WHATSOEVER encode the args and kwargs
            # somehwere so they can be retrieved, since we might be
            # passing passwords so the caching index changes when the
            # password changes -- if the user wants to do it, their
            # problem. Here, we do not (TM).
            if key_maker == None:
                key = mkid(json.dumps(( args, kwargs ), sort_keys = True), 20)
            else:
                assert callable(key_maker), \
                    "key_maker: expected callable, got {key_maker}"
                key = key_maker(*args, **kwargs)
            t = fn.cache.get_unlocked(key, None, max_age = max_age_s)
            value, ex = t
            # if there is an exception, raise it -- this means a
            # previous call found an exception that had to be cached,
            # so raise it again to avoid calling the function
            # again. If we don't want to cache, call with
            # *exclude_exceptions* or set:
            #
            # >>> setattr(exception, "cacheable") = False
            #
            # before raising
            if ex != None:
                raise ex
            do_cleanup = True
            if value != None:
                return value		# hit
            # miss! get the return value and set the cache
            ts_now = time.time()
            try:
                # call before taking the lock, it could be long
                r = fn(*args, **kwargs)

                last_cleanup_time_s = ts_now - fn.last_cleanup_ts
                if last_cleanup_time_s < 0 \
                   or last_cleanup_time_s > last_cleanup_time_max_s:
                    # check if we should cleanup before taking the lock
                    last_cleanup_location = os.path.join(fn.cache.fsdb.location, "last_cleanup")
                    try:
                        st_info = os.stat(last_cleanup_location)
                        last_cleanup_time_s = ts_now - st_info.st_mtime

                        if last_cleanup_time_s < 0 or last_cleanup_time_s < last_cleanup_time_max_s:
                            do_cleanup = False
                        else:
                            #print(f"DEBUG _lru_cache_disk doing cleanup, last {last_cleanup_time_s}s"
                            #      f" vs {last_cleanup_time_max_s} max",
                            #      file = sys.stderr)
                            ...
                    except FileNotFoundError as e:
                        # there is no last_cleanup tag, so...do cleanup
                        ...
                else:
                    do_cleanup = False

                with fn.cache.lock():
                    if do_cleanup:
                        fn.cache.lru_cleanup_unlocked(
                            max_entries,
                            last_cleanup_time_max_s = last_cleanup_time_max_s)
                        fn.last_cleanup_ts = ts_now
                    fn.cache.set_unlocked(key, r, None)
                # return value we calculated in a missed path
                return r
            except Exception as e:
                if exclude_exceptions != None:
                    for exception_t in exclude_exceptions:
                        if isinstance(e, exception_t):
                            # we are told not to cache this exception
                            raise
                if getattr(e, "cacheable", True) == False:
                    raise
                with fn.cache.lock():
                    if do_cleanup:
                        fn.cache.lru_cleanup_unlocked(
                            max_entries,
                            last_cleanup_time_max_s = last_cleanup_time_max_s)
                        fn.last_cleanup_ts = ts_now
                    fn.cache.set_unlocked(key, None, e)
                raise

            # end of embedded function

        return wrapper

    return _lru_cache_disk


_hash_sha512 = hashlib.sha512()

def _hash_file_cached(filepath, digest, cache_path, cache_entries):
    # stat info happens to be iterable, ain't that nice
    filepath_stat_hash = mkid(
        digest + filepath + "".join([ str(i) for i in os.stat(filepath) ]),
        l = 48)
    # if there is no cache location, use our preset in the user's home dir
    if cache_path == None:
        cache_path = os.path.join(
            os.path.expanduser("~"), ".cache", "file-hashes")
    makedirs_p(cache_path)
    cache = fs_cache_c(cache_path)
    with cache.lock():
        cache.lru_cleanup_unlocked(cache_entries)
        value, _ex = cache.get_unlocked(filepath_stat_hash)
        # we have read the value, so now we remove the entry and
        # if it is "valid", we recreate it, so the mtime is
        # updated and thus an LRU cleanup won't wipe it.
        # FIXME: python3 just update utime
        if value and isinstance(value, str) \
           and len(value) == 2 * _hash_sha512.digest_size:
            cache.set_unlocked(filepath_stat_hash, value)
            return value
        hoc = hash_file(hashlib.new(digest), filepath, blk_size = 8192)
        cache.set_unlocked(filepath_stat_hash, hoc.hexdigest())
        return hoc.hexdigest()


def hash_file_cached(filepath, digest,
                     cache_path = None, cache_entries = 1024):
    """
    Hash file contents and keep them in a cache in
    *~/.cache/file-hashes*.

    Next time the same file is being cached, use the cache entries (as
    long as the filepath is the same and the os.stat() signature
    doesn't change).

    :param str filepath: path to the file to hash

    :param str digest: digest to use; anything :mod:`python.hashlib` supports

    :param str cache_path: (optional; default
      *~/.cache/file-hashes*) path where
      to store the cached hashes.

    :param int cache_entries: (optional; default *1024*) how many
      entries to keep in the cache; old entries are removed to give way
      to frequently used entries or new ones (LRU).

    :returns str: hex digest

    """
    # If we have a cache
    tries_max = 10
    tries = 0
    while tries < tries_max:
        try:
            return _hash_file_cached(filepath, digest,
                                     cache_path, cache_entries)
        except FileExistsError as e:
            # ops? tried to create a cache entry and found it already
            # is there? ok, retry in case *our* version is better
            # because the file has been updated...but if we had tried
            # 10 times, bail
            if tries >= tries_max:
                raise
            tries += 1


def hash_file_maybe_compressed(hash_object, filepath, cache_entries = 128,
                               cache_path = None, tmpdir = None):
    """Run the file's contents through a hash generator, maybe
    uncompressing it first.

    Uncompression only works if the file is compressed using a filter
    like program (eg: gz, bzip2, xz) -- see :func:`maybe_decompress`.

    If caching is enabled, the results of uncompressing and hashing
    the file will be kept in a cache so that next time it can be used
    instead of decompressing the file again.

    :param hash_object: :mod:`hashlib` returned object to do hashing
      on data.

      >>> hashlib.sha512()

    :param str filepath: path to file to hash; if not compressed, it
      will be passed straight to :func:`hash_file`.

    :param int cache_entries: (optional; default *128*) if zero,
      caching is disabled. Otherwise, caching is enabled and we'll
      keep those many entries.

      The results are cached based on the hash of the compressed
      data--if the hexdigest for the compressed data is in the cache,
      it's value will be the hexdigest of the uncompressed data. If
      not, decompress, calculate and store int he cache for future
      use.

    :param str cache_path: (optional; default
      *~/.cache/compressed-hashes*) if caching is enabled, path where
      to store the cached hashes.

    :param str tmpdir: (optional; default
      */tmp/compressed-hashes.XXXXXX*) temporary directory where to
      uncompress to generate the hash.

    :returns: hexdigest of the compressed file data in string form


    **Cache database**

    Cache entries use symlinks as an atomic key/value storage system
    in a directory. These are lightweight and setting is POSIX
    atomic.

    There is an slight race condition until we move to Python3 in that
    we can't update the mtime when used. However, it is harmless
    because it means a user will decompress and update, but not create
    bad results.

    """
    assert isinstance(cache_entries, int) and cache_entries >= 0

    _basename, ext = file_is_compressed(filepath)
    if ext == None:	# not compressed, so pass through
        return hash_file(hash_object, filepath).hexdigest()

    # File is compressed
    #
    # Let's get the hash of the compressed data, using the same hash
    # object algorithm, to see if we have it cached.
    hoc = hash_file(hashlib.new(hash_object.name), filepath)
    hexdigest_compressed = hoc.hexdigest()
    if cache_entries:
        # if there is no cache location, use our preset in the user's home dir
        if cache_path == None:
            cache_path = os.path.join(
                os.path.expanduser("~"), ".cache", "compressed-hashes")
        makedirs_p(cache_path)
        cache = fs_cache_c(cache_path)
        with cache.lock():
            cache.lru_cleanup_unlocked(cache_entries)
            value = cache.get_unlocked(hexdigest_compressed)
            # we have read the value, so now we remove the entry and
            # if it is "valid", we recreate it, so the mtime is
            # updated and thus an LRU cleanup won't wipe it.
            # FIXME: python3 just update utime
            cache.set_unlocked(hexdigest_compressed, None)
            # basic verification, it has to look like the hexdigest()
            if value and len(value) == len(hoc.hexdigest()):
                # recreate it, so that the mtime shows we just used it
                # and LRU will keep it around
                cache.set_unlocked(hexdigest_compressed, value)
                return value

    # ok, we have to decompress and set a hash
    # note we relesae the lock, as this might take time

    # decompress and generate hash
    #
    # We need a tmpdir where to decompress
    if not tmpdir:
        tmpdir = tempfile.mkdtemp(prefix = "compressed-hashes.")
        tmpdir_delete = True
    else:
        tmpdir_delete = False
    # Now, because maybe_decompress() works by decompressing to a file
    # named without the extension (it is how it is), we link the file
    # with the extension to the tmpdir and tell maybe_decompress() to
    # do its thing -- then we has the raw data
    filename_tmp_compressed = os.path.join(tmpdir, os.path.basename(filepath))
    if sys.platform in ( 'linux', 'macos' ):
        os.symlink(os.path.abspath(filepath), filename_tmp_compressed)
    else:
        # sigh Windows and symlinks...
        shutil.copyfile(os.path.abspath(filepath), filename_tmp_compressed)
    filename_tmp = None
    try:
        filename_tmp = maybe_decompress(filename_tmp_compressed)
        ho = hash_file(hash_object, filename_tmp)
    finally:
        if filename_tmp:
            rm_f(filename_tmp)
        rm_f(filename_tmp_compressed)
        if tmpdir_delete:
            os.rmdir(tmpdir)

    if cache_entries:
        cache.set(hexdigest_compressed, ho.hexdigest())

    return ho.hexdigest()


def request_response_maybe_raise(response):
    if not response:
        try:
            json = response.json()
            if json != None:
                if '_message' in json:
                    message = json['_message']
                elif 'message' in json:	# COMPAT: older daemons
                    message = json['message']
                else:
                    message = "no specific error text available"
            else:
                message = "no specific error text available"
        except ValueError as e:
            message = "no specific error text available"
        logging.debug("HTTP Error: %s", response.text)
        e = requests.exceptions.HTTPError(
            "%d: %s" % (response.status_code, message))
        e.status_code = response.status_code
        e.message = response.reason
        raise e

def _os_path_split_full(path):
    """
    Split an absolute path in all the directory components
    """
    t = os.path.split(path)
    if t[0] == "/":
        l = [ t[1] ]
    else:
        l = _os_path_split_full(t[0])
        l.append(t[1])
    return l

def os_path_split_full(path):
    """
    Split an absolute path in all the directory components
    """
    parts =  _os_path_split_full(os.path.abspath(path))
    return parts

def progress(msg):
    """
    Print some sort of progress information banner to standard error
    output that will be overriden with real information.

    This only works when stdout or stderr are not redirected to files
    and is intended to give humans a feel of what's going on.
    """
    if not sys.stderr.isatty() or not sys.stdout.isatty():
        return

    ts = os.get_terminal_size()
    if len(msg) < ts.columns:
        w_len = ts.columns - len(msg)
        msg += w_len * " "
    sys.stderr.write(msg + "\r")
    sys.stderr.flush()


def digits_in_base(number, base):
    """
    Convert a number to a list of the digits it would have if written
    in base @base.

    For example:
     - (16, 2) -> [1, 6] as 1*10 + 6 = 16
     - (44, 4) -> [2, 3, 0] as 2*4*4 + 3*4 + 0 = 44
    """
    if number == 0:
        return [ 0 ]
    digits = []
    while number != 0:
        digit = int(number % base)
        number = int(number / base)
        digits.append(digit)
    digits.reverse()
    return digits

def rm_f(filename):
    """
    Remove a file (not a directory) unconditionally, ignore errors if
    it does not exist.
    """
    try:
        os.unlink(filename)
    except OSError as e:
        if e.errno != errno.ENOENT:
            raise

def makedirs_p(dirname, mode = None, reason = None):
    """
    Create a directory tree, ignoring an error if it already exists

    :param str pathname: directory tree to crate
    :param int mode: mode set the directory to
    """
    try:
        os.makedirs(dirname)
        # yes, this is a race condition--but setting the umask so
        # os.makedirs() gets the right mode would interfere with other
        # threads and processes.
        if mode:
            os.chmod(dirname, mode)
    except OSError as e:
        if not os.path.isdir(dirname):
            raise RuntimeError("%s: path for %s is not a directory: %s"
                               % (dirname, reason, e))
        if not os.access(dirname, os.W_OK):
            raise RuntimeError("%s: path for %s does not allow writes: %s"
                               % (dirname, reason, e))

def symlink_f(source, dest):
    """
    Create a symlink, ignoring an error if it already exists

    """
    try:
        os.symlink(source, dest)
    except OSError as e:
        if e.errno != errno.EEXIST or not os.path.islink(dest):
            raise



def kill_procs_using_device(device: str, with_signal = signal.SIGTERM,
                            log = logging, tag: str = ""):
    """
    Kill processes using a given device

    :param str device: path to device node (eg: /dev/ttyS0)
    :return: list of pids that got killed
    """
    assert isinstance(device, str)
    if tag:
        assert isinstance(tag, str)
        tag = ": " + tag
    p = subprocess.run(
        [ 'lsof', '-Fp', device ],
        check = False, text = True, capture_output = True)
    if not p.stdout:
        return []      	# no devices found

    # output of the command will be
    #
    ## pPID1
    ## pPID2
    ## pPID3
    ## ...
    #
    # For each pid that has the device open; we need to remove
    # the leading *p*.
    _lsof_pid_regex = re.compile("^p(?P<pid>[0-9]+)$")
    pids = set()
    for line in p.stdout.splitlines():
        m = _lsof_pid_regex.search(line)
        if not m:
            log.warning(f"{tag}{device}: can't match lsof output line: {line}")
            continue
        pid_s = m.groupdict()['pid']
        try:
            pid = int(pid_s)
        except ValueError:
            log.warning(f"{tag}{device}: can't convert PID {pid_s} to int"
                        f" from lsof output line: {line}")
            continue
        os.kill(pid, with_signal)
        pids.add(pid)
    return pids

_pids_regex = re.compile("[0-9]+")

def kill_by_cmdline(cmdline):
    """
    Kill (9) any process that matches exactly a command line

    :param str cmdline: command line to match against
    :return: list of pids that got killed

    """
    p = subprocess.run(
        [
            # -e: print to stdout what was killed
            # -f: match the full command line
            # -x: match exactly (no regex) -- we have the
            #     exact command line and none should be there
            #     running the same line
            # --signal 9: kill hard
            "pkill", "-efx", "--signal", "9", cmdline
        ],
        shell = False, check = False, capture_output = True, text = True)
    # parse the output, which looks like
    #
    ## processname1 killed (pid 30528)
    ## processname2 killed (pid 30530)
    ## ...
    #
    # just extracts the PIDs and return'em
    l = re.findall(_pids_regex, p.stdout)
    return [ int(i) for i in l ]


def _pid_grok(pid):
    if pid == None:
        return None, None
    if isinstance(pid, str):
        # Is it a PID encoded as string?
        try:
            return int(pid), None
        except ValueError:
            pass
        # Mite be a pidfile
        try:
            with open(pid) as f:
                pids = f.read()
        except IOError:
            return None, pid
        try:
            return int(pids), pid
        except ValueError:
            return None, pid
    elif isinstance(pid, int):
        # fugly
        return pid, None
    else:
        assert True, "don't know how to convert %s to a PID" % pid


def verify_timeout(what:str, timeout: float,
                   verify_f: callable, *verify_args,
                   poll_period: float = 0.25, log = logging,
                   **verify_kwargs):
    """
    Verify a condition is met before a certain timeout

    :param str what: short description of what is being verified

    :param float timeout: how long to wait for; has to be at least
      twice the poll period.

    :param callable verify_f: function to call to verify; must return
      something that evaluates to boolean *True* when ok, otherwise it
      is considered not ok.

    :param float poll_period: (optional, default 0.25s) period on
      which to call the verification function

    :param log: logger to use to report messages with INFO level.

    Any other arguments (*args* and *kwargs*) are passed to the
    verification function.
    """
    assert isinstance(what, str), \
        f"what: expected a description string; got {type(what)}"
    assert isinstance(timeout, numbers.Real) and timeout > 0, \
        f"timeout: expected a positive number; got {type(timeout)}"
    assert callable(verify_f), \
        f"verify_f: expected a callable; got {type(verify_f)}"
    assert isinstance(poll_period, numbers.Real) and poll_period > 0, \
        f"poll_period: expected a positive number; got {type(poll_period)}"
    assert poll_period < timeout/2, \
        f"poll_period: expected a lower than half the timeout"
    assert hasattr(log, "info"), \
        f"log: expected logging object; got {type(log)}"

    t0 = t = time.time()
    while True:
        if t - t0 > timeout:
            log.info(
                f"{what}: verifying with {verify_f} timed out at"
                f" +{t-t0:.1f}/{timeout}s")
            raise TimeoutError(f"{what}: timedout at +{t-t0:.1f}/{timeout}s")
        if verify_f(*verify_args, **verify_kwargs):
            log.info(
                f"{what}: verified with {verify_f} at +{t-t0:.1f}/{timeout}s")
            return
        time.sleep(poll_period)		# Give it .1s to come up
        t = time.time()
    assert()


def process_alive(pidfile, path = None):
    """
    Return if a process path/PID combination is alive from the
    standpoint of the calling context (in terms of UID permissions,
    etc).

    :param str pidfile: path to pid file (or)
    :param str pidfile: PID of the process to check (in str form) (or)
    :param int pidfile: PID of the process to check
    :param str path: path binary that runs the process

    :returns: PID number if alive, *None* otherwise (might be running as a
      separate user, etc)
    """
    if path:
        paths = path + ": "
    else:
        paths = ""
    pid, _pidfile = _pid_grok(pidfile)
    if pid == None:
        return None
    try:
        os.kill(pid, 0)
    except OSError as e:
        if e.errno == errno.ESRCH:	# Not running
            return None
        if e.errno == errno.EPERM:	# Running, but not our user?
            return None
        raise RuntimeError("%scan't signal pid %d to test if running: %s"
                           % (paths, pid, e))
    if not path:
        return pid
    # Thing is running, let's see what it is
    try:
        _path = os.readlink("/proc/%d/exe" % pid)
    except OSError as e:
        # Usually this means it has died while we checked
        return None
    if path == _path:
        return pid
    else:
        return None


log_pt = logging.getLogger("process_terminate")

def process_terminate(pid, pidfile = None, tag = None,
                      use_signal = signal.SIGTERM,
                      path = None, wait_to_kill = 0.25, log = log_pt):
    """Terminate a process (TERM and KILL after 0.25s)

    :param pid: PID of the process to kill; this can be an
      integer, a string representation of an integer or a path to a
      PIDfile.

    :param str pidfile: (optional) pidfile to remove [deprecated]

    :param str path: (optional) path to the binary

    :param str tag: (optional) prefix to error messages

    :param int use_signal: (optional; default SIGTERM) signal to send
      to stop the process (see signal.SIG*).
    """
    if tag == None:
        if path:
            _tag = path
        else:
            _tag = ""
    else:
        _tag = tag + ": "
    _pid, _pidfile = _pid_grok(pid)
    log.error("%s: killing %s (%s/%s) with %s (path %s)",
              tag, _pid, pid, pidfile, use_signal, path)
    if _pid == None:
        # Nothing to kill
        return
    if path:
        # Thing is running, let's see what it is
        try:
            _path = os.readlink("/proc/%d/exe" % _pid)
            log.error("%s: killing %s: path resolved to %s",
                      tag, _pid, _path)
        except OSError as e:
            # Usually this means it has died while we checked
            log.error("%s: killing %s: reading PID's exe: exception %s",
                      tag, _pid, e)
            return None
        if os.path.abspath(_path) != os.path.abspath(path):
            log.error("%s: killing %s: path to binary for process (%s) does "
                      "not match path specified (%s)",
                      tag, _pid, _path, path)
            return None	            # Not our binary
    try:
        signal_name = str(use_signal)
        os.kill(_pid, use_signal)
        log.error("%s: signal %s with %s", tag, _pid, signal_name)
        time.sleep(wait_to_kill)
        signal_name = "SIGKILL"
        os.kill(_pid, signal.SIGKILL)
        log.error("%s: killed %s with %s", tag, _pid, signal_name)
    except OSError as e:
        if e.errno == errno.ESRCH:	# killed already
            return
        else:
            raise RuntimeError("%scan't %s: %s"
                               % (tag, signal_name, str(e)))
    finally:
        if _pidfile:
            rm_f(_pidfile)
        if pidfile:	# Extra pidfile to remove, kinda deprecated
            rm_f(pidfile)


def process_started(pidfile, path,
                    tag = None, log = None,
                    verification_f = None,
                    verification_f_args = None,
                    timeout = 5, poll_period = 0.3):
    if log == None:
        log = logging
    if tag == None:
        tag = path
    t0 = time.time()		# Verify it came up
    while True:
        t = time.time()
        if t - t0 > timeout:
            log.error("%s: timed out (%ss) starting process", tag, timeout)
            return None
        time.sleep(poll_period)		# Give it .1s to come up
        pid = process_alive(pidfile, path)
        if pid == None:
            log.debug("%s: no %s PID yet (+%.2f/%ss), re-checking pidfile %s",
                      tag, path, t - t0, timeout, pidfile)
            continue
        # PID found, if there is a verification function, let's run it
        break
    if verification_f:
        log.debug("%s: pid %d found at +%.2f/%ss), verifying",
                  tag, pid, t - t0, timeout)
        while True:
            if t - t0 > timeout:
                log.error("%s: timed out (%ss) verifying process pid %d",
                          tag, timeout, pid)
                return None
            if verification_f(*verification_f_args):
                log.debug("%s: started (pid %d) and verified at +%.2f/%ss",
                          tag, pid, t - t0, timeout)
                return pid
            time.sleep(poll_period)		# Give it .1s to come up
            t = time.time()
    else:
        log.debug("%s: started (pid %d) at +%.2f/%ss)",
                  tag, pid, t - t0, timeout)
        return pid

def origin_get(depth = 1):
    """
    Return the name of the file and line from which this was called
    """
    o = inspect.stack()[depth]
    return "%s:%s" % (o[1], o[2])


def origin_get_object_path(o):
    return inspect.getsourcefile(o)

def origin_get_object(o):
    return "%s:%s" % (inspect.getsourcefile(o),
                      inspect.getsourcelines(o)[1])

def origin_fn_get(depth = 1, sep = ":"):
    """
    Return the name of the function and line from which this was called
    """
    frame = inspect.stack()[depth][0]
    return frame.f_code.co_name + sep + "%d" % frame.f_lineno

def kws_update_type_string(kws, rt, kws_origin = None, origin = None,
                           prefix = ""):
    # FIXME: rename this to _scalar
    # FIXME: make this replace subfields as .
    #        ['bsps']['x86']['zephyr_board'] = 'arduino_101' becomes
    #        'bsps.x86.zephyr_board' = 'arduino_101'
    """
    Given a dictionary, update the second only using those keys with
    string values

    :param dict kws: destination dictionary
    :param dict d: source dictionary
    """
    assert isinstance(kws, dict)
    if not isinstance(rt, dict):
        # FIXME: this comes from the remote server...
        return
    for key, value in rt.items():
        if value == None:
            kws[prefix + key] = ""
            if kws_origin and origin:
                kws_origin[prefix + key] = origin
        elif isinstance(value, str) \
           or isinstance(value, numbers.Integral):
            kws[prefix + key] = value
            if kws_origin and origin:
                kws_origin[prefix + key] = origin
        elif isinstance(value, bool):
            kws[prefix + key] = value

def _kws_update(kws, rt, kws_origin = None, origin = None,
                prefix = ""):
    """
    Given a dictionary, update the second only using those keys from
    the first string values

    :param dict kws: destination dictionary
    :param dict d: source dictionary
    """
    assert isinstance(kws, dict)
    if not isinstance(rt, dict):
        return
    for key, value in rt.items():
        if value == None:
            kws[prefix + key] = ""
            if kws_origin and origin:
                kws_origin[prefix + key] = origin
        else:
            kws[prefix + key] = value
            if kws_origin and origin:
                kws_origin[prefix + key] = origin

def kws_update_from_rt(kws, rt, kws_origin = None, origin = None,
                       prefix = ""):
    """
    Given a target's tags, update the keywords valid for exporting and
    evaluation

    This means filtering out things that are not strings and maybe
    others, decided in a case by case basis.

    We make sure we fix the type and 'target' as the fullid.
    """
    # WARNING!!! This is used by both the client and server code
    assert isinstance(kws, dict)
    assert isinstance(rt, dict)
    if origin == None and 'url' in rt:
        origin = rt['url']
    if origin == None:
        origin = origin_get(2)
    else:
        assert isinstance(origin, str)

    _kws_update(kws, rt, kws_origin = kws_origin,
                origin = origin, prefix = prefix)
    if 'fullid' in rt:
        # Clients have full id in the target tags (as it includes the
        # server AKA')
        kws[prefix + 'target'] = file_name_make_safe(rt['fullid'])
    else:
        # Said concept does not exist in the server...
        kws[prefix + 'target'] = file_name_make_safe(rt['id'])
    kws[prefix + 'type'] = rt.get('type', 'n/a')
    if kws_origin:
        assert isinstance(kws_origin, dict)
        kws_origin[prefix + 'target'] = origin
        kws_origin[prefix + 'type'] = origin
    # Interconnects need to be exported manually
    kws['interconnects'] = {}
    if 'interconnects' in rt:
        _kws_update(kws['interconnects'], rt['interconnects'],
                    kws_origin = kws_origin,
                    origin = origin, prefix = prefix)


def if_present(ifname):
    """
    Return if network interface *ifname* is present in the system

    :param str ifname: name of the network interface to remove
    :returns: True if interface exists, False otherwise
    """
    return os.path.exists("/sys/class/net/" + ifname)

def if_index(ifname):
    """
    Return the interface index for *ifname* is present in the system

    :param str ifname: name of the network interface
    :returns: index of the interface, or None if not present
    """
    try:
        with open("/sys/class/net/" + ifname + "/ifindex") as f:
            index = f.read().strip()
            return int(index)
    except IOError:
        raise IndexError("%s: network interface does not exist" % ifname)

def if_find_by_mac(mac, physical = True):
    """
    Return the name of the physical network interface whose MAC
    address matches *mac*.

    Note the comparison is made at the string level, case
    insensitive.

    :param str mac: MAC address of the network interface to find
    :param bool physical: True if only look for physical devices (eg:
      not vlans); this means there a *device* symlink in
      */sys/class/net/DEVICE/*
    :returns: Name of the interface if it exists, None otherwise
    """
    assert isinstance(mac, str)
    for path in glob.glob("/sys/class/net/*/address"):
        if physical and not os.path.exists(os.path.dirname(path) + "/device"):
            continue
        with open(path) as f:
            path_mac = f.read().strip()
            if path_mac.lower() == mac.lower():
                return os.path.basename(os.path.dirname(path))
    return None

def if_remove(ifname):
    """
    Remove from the system a network interface using
    *ip link del*.

    :param str ifname: name of the network interface to remove
    :returns: nothing
    """
    subprocess.check_call("ip link del " + ifname, shell = True)

def if_remove_maybe(ifname):
    """
    Remove from the system a network interface (if it exists) using
    *ip link del*.

    :param str ifname: name of the network interface to remove
    :returns: nothing
    """
    if if_present(ifname):
        if_remove(ifname)

def ps_children_list(pid):
    """
    List all the PIDs that are children of a give process

    :param int pid: PID whose children we are looking for
    :return: set of PIDs children of *PID* (if any)
    """
    cl = set()
    try:
        for task_s in os.listdir("/proc/%d/task/" % pid):
            task = int(task_s)
            with open("/proc/%d/task/%d/children" % (pid, task)) as childrenf:
                children = childrenf.read()
                for child in children.split():
                    if child != pid:
                        cl.add(int(child))
    except OSError as e:
        if e.errno != errno.ENOENT:
            raise

    f = set()
    for child_pid in cl:
        f.update(ps_children_list(child_pid))
    f.update(cl)
    return f

def ps_zombies_list(pids):
    """
    Given a list of PIDs, return which are zombies

    :param pids: iterable list of numeric PIDs
    :return: set of PIDs which are zombies
    """
    zombies = set()
    for pid in pids:
        try:
            with open("/proc/%d/stat" % pid) as statf:
                stat = statf.read()
                if ") Z " in stat:
                    zombies.add(pid)
        except IOError as e:
            if e.errno != errno.ENOENT:
                raise
            # If the PID doesn't exist, ignore it
    return zombies

def version_get(module, name):
    try:
        # Try version module created during installation by
        # {,ttbd}/setup.py into {ttbd,tcfl}/version.py.
        #
        # We use two different version modules to catch be able to
        # catch mismatched installations
        importlib.import_module(module.__name__ + ".version")
        return module.version.version_string
    except ImportError as _e:
        pass
    # Nay? Maybe a git tree because we are running from the source
    # tree during development work?
    _src = os.path.abspath(module.__file__)
    _srcdir = os.path.dirname(_src)
    try:
        git_version = subprocess.check_output(
            "git describe --tags --always --abbrev=7 --dirty".split(),
            cwd = _srcdir, stderr = subprocess.STDOUT, encoding = 'utf-8')
        # RPM versions can't have dash (-), so use (.)
        version = git_version.strip().replace("-", ".")
        # version should match the standard format for python packages
        # https://peps.python.org/pep-0440/
        version_match = re.match(
            "^v([0-9]+.[0-9]+.[0-9]+).[a-z0-9]+(.dirty)?", version)
        if not version_match:
            return "vNA"
        version = version_match[1]
        # If dirty tag is present add .dev0 to version
        if version_match[2]:
            version += '.dev0'
        return version
    except subprocess.CalledProcessError as _e:
        print("Unable to determine %s (%s) version: %s"
              % (name, _srcdir, _e.output), file = sys.stderr)
        return "vNA"
    except OSError as e:
        # At this point, logging is still not initialized; don't
        # crash, just report a dummy version
        print("Unable to determine %s (%s) version "
              " (git not installed?): %s" % (name, _srcdir, e),
              file = sys.stderr)
        return "vNA"

def tcp_port_busy(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
        s.close()
        del s
        return False
    except socket.error as e:
        if e.errno == errno.EADDRINUSE:
            return True
        raise

# FIXME: this thing sucks, it is obviously racy, but I can't figure
# out a better way -- we can't bind to (0) because we have plenty of
# daemons that need to get assigned more than one port and then it is
# impossible to get from them where did they bind (assuming they can
# do it)
def tcp_port_assigner(ports = 1, port_range = (1025, 65530)):
    assert isinstance(port_range, tuple) and len(port_range) == 2 \
        and port_range[0] > 0 and port_range[1] < 65536 \
        and port_range[0] + 10 < port_range[1], \
        "port range has to be (A, B) with A > 0 and B < 65536, A << B; " \
        "got " + str(port_range)
    max_tries = 1000
    while max_tries > 0:
        port_base = random.randrange(port_range[0], port_range[1])
        for port_cnt in range(ports):
            if tcp_port_busy(port_base + port_cnt):
                continue
            else:
                return port_base
        max_tries -= 1
    raise RuntimeError("Cannot assign %d ports" % ports)

def tcp_port_connectable(hostname, port):
    """
    Return true if we can connect to a TCP port
    """
    try:
        with contextlib.closing(socket.socket(socket.AF_INET,
                                              socket.SOCK_STREAM)) as sk:
            sk.settimeout(5)
            sk.connect((hostname, port))
            return True
    except socket.error:
        return False

def conditional_eval(tag, kw, conditional, origin,
                     kind = "conditional"):
    """
    Evaluate an action's conditional string to determine if it
    should be considered or not.

    :returns bool: True if the action must be considered, False
      otherwise.
    """
    if conditional == None:
        return True
    try:
        return expr_parser.parse(conditional, kw)
    except Exception as e:
        raise Exception("error evaluating %s %s "
                        "'%s' from '%s': %s"
                        % (tag, kind, conditional, origin, e)) from e

def check_dir(path, what):
    if not os.path.isdir(path):
        raise RuntimeError("%s: path for %s is not a directory" % (path, what))

def check_dir_writeable(path, what):
    check_dir(path, what)
    if not os.access(path, os.W_OK):
        raise RuntimeError("%s: path for %s does not allow writes"
                           % (path, what))

def prctl_cap_get_effective():
    """
    Return an integer describing the effective capabilities of this process
    """
    # FIXME: linux only
    # CAP_NET_ADMIN is 12 (from /usr/include/linux/prctl.h
    with open("/proc/self/status") as f:
        s = f.read()
        r = re.compile(r"^CapEff:\s(?P<cap_eff>[0-9a-z]+)$", re.MULTILINE)
        m = r.search(s)
        if not m or not 'cap_eff' in m.groupdict():
            raise RuntimeError("Cannot find effective capabilities "
                               "in /proc/self/status: %s",
                               m.groupdict() if m else None)
        return int(m.groupdict()['cap_eff'], 16)


def which(cmd, mode = os.F_OK | os.X_OK, path = None):
    """Given a command, mode, and a PATH string, return the path which
    conforms to the given mode on the PATH, or None if there is no such
    file.

    `mode` defaults to os.F_OK | os.X_OK. `path` defaults to the result
    of os.environ.get("PATH"), or can be overridden with a custom search
    path.

    .. note: Lifted from Python 3.6
    """
    # Check that a given file can be accessed with the correct mode.
    # Additionally check that `file` is not a directory, as on Windows
    # directories pass the os.access check.
    def _access_check(fn, mode):
        return (os.path.exists(fn) and os.access(fn, mode)
                and not os.path.isdir(fn))

    # If we're given a path with a directory part, look it up directly
    # rather than referring to PATH directories. This includes
    # checking relative to the current directory, e.g. ./script
    if os.path.dirname(cmd):
        if _access_check(cmd, mode):
            return cmd
        return None

    if path is None:
        path = os.environ.get("PATH", os.defpath)
    if not path:
        return None
    path = path.split(os.pathsep)

    # On other platforms you don't have things like PATHEXT to tell you
    # what file suffixes are executable, so just pass on cmd as-is.
    files = [cmd]

    seen = set()
    for _dir in path:
        normdir = os.path.normcase(_dir)
        if not normdir in seen:
            seen.add(normdir)
            for thefile in files:
                name = os.path.join(_dir, thefile)
                if _access_check(name, mode):
                    return name
    return None

def ttbd_locate_helper(filename, share_path, log = logging, relsrcpath = ""):
    """
    Find the path to a TTBD file, depending on we running from source
    or installed system wide.

    :param str filename: name of the TTBD file we are looking for.
    :param str share_path: path where share data will be installed
    :param str relsrcpath: path relative to the running binary in the source
    """
    # Simics needs an image with a bootloader, we use grub2 and we
    # share the setup-efi-grub2-elf.sh implementation from grub2elf.
    _src = os.path.abspath(sys.argv[0])
    _srcdir = os.path.dirname(_src)
    # Running from source tree
    cmd_path = os.path.join(_srcdir, relsrcpath, filename)
    if os.path.exists(cmd_path):
        return cmd_path
    # System-wide install in the same prefix -> ../share/tcf
    cmd_path = os.path.join(share_path, filename)
    log.debug("looking for %s" % cmd_path)
    if os.path.exists(cmd_path):
        return cmd_path
    raise RuntimeError("Can't find util %s" % filename)

def raise_from(what, cause):
    """
    Forward compath to Python 3's raise X from Y
    """
    setattr(what, "__cause__", cause)
    raise what



#: Regex to filter out ANSI characters from text, to ease up debug printing
#:
#: Use as:
#:
#: >>> data = commonl.ansi_regex.sub('', source_data)
#:
# https://stackoverflow.com/a/14693789
ansi_regex = re.compile(r'''
    (?: # either 7-bit C1, two bytes, ESC Fe (omitting CSI)
        \x1B
        [@-Z\\-_]
    |   # or a single 8-bit byte Fe (omitting CSI)
        [\x80-\x9A\x9C-\x9F]
    |   # or CSI + control codes
        (?: # 7-bit CSI, ESC [
            \x1B\[
        |   # 8-bit CSI, 9B
            \x9B
        )
        [0-?]*  # Parameter bytes
        [ -/]*  # Intermediate bytes
        [@-~]   # Final byte
    )
''', re.VERBOSE)



def ansi_strip(s):
    """
    Strip ANSI sequences from a string

    :param str s: string to strip ANSI sequences from
    :returns s: ANSI-stripped string
    """
    return ansi_regex.sub('', s)


class dict_missing_c(dict):
    """
    A dictionary that returns as a value a string KEY_UNDEFINED_SYMBOL
    if KEY is not in the dictionary.

    This is useful for things like

    >>> "%(idonthavethis)" % dict_missing_c({"ihavethis": True"}

    to print "idonthavethis_UNDEFINED_SYMBOL" intead of raising KeyError
    """
    def __init__(self, d, missing = None):
        assert isinstance(d, dict)
        assert missing == None or isinstance(missing, str)
        dict.__init__(self, d)
        self.missing = missing

    def __getitem__(self, key):
        if self.__contains__(key):
            return dict.__getitem__(self, key)
        if self.missing:
            return self.missing
        return "%s_UNDEFINED_TEMPLATE.%s" % (key, origin_fn_get(2, "."))

def ipv4_len_to_netmask_ascii(length):
    return socket.inet_ntoa(struct.pack('>I', 0xffffffff ^ ((1 << (32 - length) ) - 1)))

#: Simple general keyring redirectory
#:
#: Any configuration file can add entries to this dictionary, that
#: then can be used by password_lookup() to find passwords when not
#: specified and needed.
#:
#: This is mainly used when passwords will be shared in different
#: parts of the infrastructure and it is easier to refer to them from
#: central location.
passwords = {
    # Simple match username/hostname to password
    #"billy@thismachine.com": "badS3cre7",

    # Match a regular expression for account/hostname to a password
    # located in a file that password_get() will reead
    #re.compile("admin@r[0-9]+p[0-9]+..*.deacluster.intel.com"): \
    #    "FILE:/etc/ttbd-production/pwd.pdu.admin",

}

def password_lookup(entry):
    for entry_r, value in passwords.items():
        if isinstance(entry_r, str) and entry_r == entry:
            return value
        elif isinstance(entry_r, re.Pattern):
            m = entry_r.search(entry)
            if not m:
                continue
            if '%(' in value:
                value = value % m.groupdict()
            return value
    raise RuntimeError(f"can't find a password for entry '{entry}'")


#: List of file path regexes where we allow reading passwords from for
#: :func:`commonl.password_get()` when it uses the *FILE:* prefix for
#: passwords.
#:
#: To add:
#:
#: >>> import re
#: >>> import commonl
#: >>> commonl.password_get_file_paths_valid[re.compile("/etc/ttbd-production/pwd\..*$")] = commonl.origin_get()
#:
password_get_file_paths_valid = {
    # keyed by compiled regex, value is origin
    #re.compile("/etc/ttbd-production/pwd\..*$"): commonl.origin_get(),
    #re.compile("/etc/ttbd-production/pwd\..*$"): commonl.origin_get(),
}


def password_get(domain, user, password):
    """Get the password for a domain and user

    This returns a password obtained from a configuration file, maybe
    accessing secure password storage services to get the real
    password. This is intended to be use as a service to translate
    passwords specified in config files, which in some time might be
    cleartext, in others obtained from services.

    >>> real_password = password_get("somearea", "rtmorris", "KEYRING")

    will query the *keyring* service for the password to use for user
    *rtmorris* on domain *somearea*.

    >>> real_password = password_get("somearea", "rtmorris", "KEYRING:Area51")

    would do the same, but *keyring*'s domain would be *Area51*
    instead.

    >>> real_password = password_get(None, "rtmorris",
    >>>                              "FILE:/etc/config/some.key")

    would obtain the password from the contents of file
    */etc/config/some.key*.

    >>> real_password = password_get("somearea", "rtmorris", "sikrit")

    would just return *sikrit* as a password.

    :param str domain: a domain to which this password operation
      applies; see below *password* (can be *None*)

    :param str user: the username for maybe obtaining a password from
      a password service; see below *password*.

    :param str password: a password obtained from the user or a
      configuration setting; can be *None*. If the *password* is

      In a URL form, some characters will mess up with the
      interpretation of the parts in a
      *USERNAME:PASSWORD@HOSTNAME:PORT* format. Use a FILE:, KEYRING:
      or ENV: format as much as you can.

      - *KEYRING[:DOMAIN[:USER]]* will ask the keyring for the
        password for domain *DOMAIN* for username *USER*; if *DOMAIN*
        or *USER* are not specified, they are taken from the arguments.

      - *FILE:PATH* (or *FILE=PATH*) will read the password from
        filename *PATH*.

        in the *PATH*, the / character will/can mess with parsing of
        URLs, so use %% for a /.

      - *ENV:DOMAIN* (or *ENV:DOMAIN*) will read the password from
        an environment variable called DOMAIN_PASSWORD

      - *CREDFILE:NAME* (or *CREDFILE=NAME*) will read the password
        from a credential file called *NAME* in the directory pointed
        to by environment variable *CREDENTIALS_DIRECTORY*.

        This is intended for use with systemd service credentials
        ("systemd credentials"), where systemd exposes credentials to
        the service in a private credentials directory and sets
        *CREDENTIALS_DIRECTORY* for the service process.

        This mode is systemd-specific. It raises:

        - *RuntimeError* if *CREDENTIALS_DIRECTORY* is not defined
        - *FileNotFoundError* if the credentials directory does not exist
        - *FileNotFoundError* if the requested credential file does not exist

        References:

        - systemd credential concepts:
          https://systemd.io/CREDENTIALS/
        - official man pages:
          https://www.freedesktop.org/software/systemd/man/systemd.exec.html
          https://www.freedesktop.org/software/systemd/man/systemd-creds.html
          https://www.freedesktop.org/software/systemd/man/systemd-run.html

        Practical blog-style overviews:

        - https://smallstep.com/blog/systemd-creds-hardware-protected-secrets/
        - https://www.redhat.com/en/blog/new-systemd-features-rhel-10

        Example enrollment into a service-scoped credentials source
        directory (administrator-managed, pre-systemd load source)
        (note we use SOMESECRETID as a consistent name for the filename
        and the label)::

          $ install -d -m 0700 /etc/credentials/SERVICENAME
          $ sudo systemd-creds encrypt \
              --name=SOMESECRETID \
              - \
              /etc/credentials/SERVICENAME/SOMESECRETID
          <type the secret in the stdin, then Ctrl-D>

        Now */etc/credentials/SERVICENAME/SOMESECRETID* is a file
        containing the secret, encrypted with a key that is
        hardware-protected and only available to the service process
        running under systemd with credentials support enabled. The
        goods to decrypt the are in the system's TPM and thus the
        crypted file is safe even if the system is compromised, eg, the
        disk is stolen (if TPM is set properly, see doc above).

        You can view the secret with::

          $ sudo systemd-creds decrypt \
              --name=SOMESECRETID \
              /etc/credentials/SERVICENAME/SOMESECRETID
          <the secret is printed to stdout>

        You can then ask systemd to load those credentials::

          [Service]
          LoadCredential=SOMESECRETID:/etc/credentials/SERVICENAME/SOMESECRETID
          ...
          ExecStart=/usr/bin/my-service


        Or add to an existing unit:

          $ mkdir -p /etc/systemd/system/ttbd.service.d

          $ tee /etc/systemd/system/ttbd.service.d/credentials.conf <<'EOF'
          [Service]
          LoadCredentialEncrypted=SOMESECRETID:/etc/credentials/SERVICENAME/SOMESECRETID
          LoadCredentialEncrypted=SOMESECRETID2:/etc/credentials/SERVICENAME/SOMESECRETID2
          EOF

          $ systemctl daemon-reload
          $ systemctl restart ttbd.service

        Then configuration can use:

        >>> password = "CREDFILE:SOMESECRETID"

        Note this mode only works when launched by systemd with
        credentials support enabled for the unit.


      Note that using the colon notation *FILE:PATH* can make some URL
      parsing not work, hence you can default to using =

    :returns: the actual password to use

    Password management procedures (FIXME):

    - to set a password in the keyring::

        $ echo KEYRINGPASSWORD | gnome-keyring-daemon --unlock
        $ keyring set "USER"  DOMAIN
        Password for 'DOMAIN' in 'USER': <ENTER PASSWORD HERE>

    - to be able to run the daemon has to be executed under a dbus session::

        $ dbus-session -- sh
        $ echo KEYRINGPASSWORD | gnome-keyring-daemon --unlock
        $ ttbd...etc

    """
    # FIXME: implement expanding user from ENV[:DOMAIN],
    # KEYRING[:DOMAIN] and FILE[:LOCATION]
    assert domain == None or isinstance(domain, str)
    assert isinstance(user, str) or user == None
    assert password == None or isinstance(password, str)

    if not password:
        return

    # Load from the keyring
    def _keyring_get(domain, user):
        if keyring_available == False:
            raise RuntimeError("keyring: not available")

        password = keyring.get_password(domain, user)
        if password == None:
            raise RuntimeError(
                f"keyring: no password for user {user} @ {domain}")
        return password

    if password == "KEYRING":
        return _keyring_get(domain, user)

    if password.startswith("KEYRING:"):
        _, domain = password.split(":", 1)
        if ":" in domain:	# override user to load if specified
            domain, user = domain.split(":", 1)
        return _keyring_get(domain, user)

    if password.startswith("KEYRING="):
        _, domain = password.split("=", 1)
        if ":" in domain:	# override user to load if specified
            domain, user = domain.split(":", 1)
        return _keyring_get(domain, user)

    # Load from a file?
    def _file_get(filename):
        if password_get_file_paths_valid:
            for path_regex, origin in password_get_file_paths_valid.items():
                if path_regex.search(filename):
                    log.info(
                        f"password_get(): allowing read from {filename}"
                        f" due to {path_regex.pattern} @{origin}")
                    break
            else:
                raise PermissionError(
                    f"{filename}: tried to read from location not allowed"
                    " by commonl.password_get_file_path_valid")

        with open(filename) as f:
            return f.read().strip()

    if password.startswith("FILE:"):
        _, filename = password.split(":", 1)
        # hack to allow specifying slashes in URLs and for them to parse ok.
        filename = filename.replace("%%", "/")
        return _file_get(filename)

    if password.startswith("FILE="):
        _, filename = password.split("=", 1)
        return _file_get(filename)

    elif password.startswith("FILE"):
        return _file_get(domain)

    # Load from environment? DOMAIN_PASSWORD
    def _env_get(domain):
        val = os.getenv(f"{domain}_PASSWORD")
        if val == None:
            raise RuntimeError(
                f"commonl.password_get(): no password set in environment"
                f" for domain {domain} (no environment variable"
                f" {domain}_PASSWORD)")
        return val

    if password.startswith("ENV:"):
        _, domain = password.split(":", 1)
        return _env_get(domain)
    elif password.startswith("ENV="):
        _, domain = password.split("=", 1)
        return _env_get(domain)
    elif password == "ENV":
        return _env_get(domain)

    # Load from systemd credentials directory? CREDENTIALS_DIRECTORY/NAME
    def _credfile_get(cred_name):
        if not cred_name:
            raise ValueError("commonl.password_get(): empty credential file name")
        if not re.match(r"^[-\._a-zA-Z0-9]+$", cred_name):
            raise ValueError(
                "commonl.password_get(): invalid credential file"
                f" name '{cred_name}'; only [-\._a-zA-Z0-9] allowed")
        credentials_directory = os.getenv("CREDENTIALS_DIRECTORY")
        if credentials_directory is None:
            raise RuntimeError(
                "commonl.password_get(): CREDENTIALS_DIRECTORY is not defined; "
                "CREDFILE requires running under systemd credentials context")
        if not os.path.isdir(credentials_directory):
            raise FileNotFoundError(
                f"{credentials_directory}: credentials directory does not exist")
        filename = os.path.join(credentials_directory, cred_name)
        if not os.path.isfile(filename):
            raise FileNotFoundError(f"{filename}: credential file not found")
        with open(filename) as f:
            return f.read().strip()

    if password.startswith("CREDFILE:"):
        _, cred_name = password.split(":", 1)
        return _credfile_get(cred_name)
    if password.startswith("CREDFILE="):
        _, cred_name = password.split("=", 1)
        return _credfile_get(cred_name)


    return password			# passthough, no special handling



def split_user_pwd_hostname(s, expand_password: bool = True):
    """
    Return a tuple decomponsing ``[USER[:PASSWORD]@HOSTNAME``

    :returns: tuple *( USER, PASSWORD, HOSTNAME )*, *None* in missing fields.

    See :func:`password_get` for details on how the password is handled.
    """
    assert isinstance(s, str)
    user = None
    password = None
    hostname = None
    if '@' in s:
        # some people use @ for passwords....split starting right so we pick
        user_password, hostname = s.rsplit('@', 1)
    else:
        user_password = ""
        hostname = s
    if ':' in user_password:
        user, password = user_password.split(':', 1)
    else:
        user = user_password
        password = None
    if expand_password:
        password = password_get(hostname, user, password)
    return user, password, hostname


def url_remove_user_pwd(url):
    """
    Given a URL, remove the username and password if any::

      print(url_remove_user_pwd("https://user:password@host:port/path"))
      https://host:port/path
    """
    _url = url.scheme + "://" + url.hostname
    if url.port:
        _url += ":%d" % url.port
    if url.path:
        _url += url.path
    return _url



def value_from_str_casting(arg_value: str,
                           split_char: str = ":",
                           sequence_split_char: str = "~"):
    """
    Convert a value from a string, casting it to an specific type

    :param str arg_value: an spec of the type *[TYPE:]VALUE*; type is
      any of:

      - b|bool convert to boolean; *true* any case evals to *True*;
        otherwise *False*.

      - i|int convert to base 10 integer

      - f|float convert to base 10 float

      - s|str convert to string (this allows to specify strings that
        include the separation character :)

      - c|class|o|object convert to a Python object; if it includes a
        module prefix (eg: for *o:something.another.bleh*, the module
        *something.another* will be imported first)

       ~ is used to separate multiple separate values to create a
       list; if you need to do a ~, use %ASCII encoding (eg: %7e for ~)

    :returns: the object if conversion is valid or exists

    Examples:

      i:4 -> 4 as integer
      int:4 -> 4 as integer

      f:5.04
      float:5.04 -> 5.04 float

      class:module1.submodule2.classname -> type *classname*
        in module *module1.submodule2*

      o:os.path.isfile -> function *os.path.isfile*


    https://developers.google.com/search/docs/crawling-indexing/url-structure

    """
    if sequence_split_char in arg_value:
        arg_value_l = arg_value.split(sequence_split_char)
        r_value = []
    else:
        arg_value_l = [ arg_value ]
        r_value = None
    for arg_value in arg_value_l:
        if split_char in arg_value:
            type_str, value_str = arg_value.split(split_char, 1)
            if type_str in ('bool', 'b'):
                value = value_str.lower() == 'true'
            elif type_str in ( 'int', 'i' ):
                value = int(value_str)
            elif type_str in ( 'float', 'f' ):
                value = float(value_str)
            elif type_str in ( 'str', 's' ):
                value = value_str
            elif type_str in ( 'class', 'c', 'object', 'o' ):
                value = getattr(builtins, type_str, None)
                if value == None:	# might be a custom type
                    try:
                        module_name, class_name = value_str.rsplit(".", 1)
                        module = importlib.import_module(module_name)
                        return getattr(module, class_name)
                    except Exception as e:
                        raise ValueError(
                            f"can't find type/object '{arg_value}': {e}") \
                            from e
            else:
                raise ValueError(
                    f"unsupported type {type_str} for argument {arg_value}")
        else:
            value = arg_value
        if isinstance(r_value, list):
            r_value.append(value)
        else:
            r_value = value
    return r_value



def flat_kv_to_nested_casting(args: dict):
    """
    Convert a dictionary of flat key-values to a nested dictionary,
    casting the values as specified

    :param dict list: list of key:str/value tuples

       key *some.key.key2* value *float:3* will be converted to
       *['some']['key']['key2'] = 3*

    :returns dict: nested dictionary of native python types
    """
    assert_list_of_types(args, "args", "tuple:name,value", tuple)
    d = {}
    # match something[ANOTHER]
    for k, v in args:
        # something.another.andanother -> [ something, another, andanother ]
        fields = k.split(".")
        _d = d		# we'll use this to iterate
        for field in fields[:-1]:
            if field not in _d:		# create non-existent field
                _d[field] = {}
            elif type(_d[field]) != dict:	# override non-dict field
                _d[field] = {}
            _d = _d[field]		# iterate to next level down

        field_leaf = fields[-1]
        if field_leaf.endswith("[]"):
            field_leaf = field_leaf[:-2]
            v_current = _d.get(field_leaf, None)
            if v_current == None or not isinstance(v_current, list):
                _d[field_leaf] = list()
            _d[field_leaf].append(value_from_str_casting(v))
        else:
            _d[field_leaf] = value_from_str_casting(v)
    return d



def factory(device_spec: str, base_type = None,
            scheme_map: dict = None, **kwargs):
    """Create an object of a type given by a URL

    The scheme is mapped to the class/type, the netloc is passed as
    first argument, the path (if given) as *path* kwarg and any
    parameter as extra *kwargs*; types are casted if specified.

    :param str device_spec: a URL specification such as::

        CLASSNAME://[TYPE!]NETLOC/[PATH]?[PARAMETER1=[TYPE1:]VALUE1[&PARAMETER2=[TYPE2:]VALUE2][...]]]]")

      - CLASSNAME: a class that can be instantiated

        if *CLASSNAME* is *alias*, then the return value will be
        tuple *( CLASSNAME, NETLOC )*

      - NETLOC: will be passed as first argument (if present)

        for no netloc, do three forward slashes, like *scheme:///path?param1=value1*

        if *[TYPE!]* is present, the NETLOC is casted to that type; it
        needs to be be used (eg: prefixing *str!*) to force parsing as
        a string when a port is specified in a *NETLOC* such as::

           HOSTNAME:PORT

      - PATH: if given is passed as kwarg *path*

      - Any parameters after *?* are casted (if TYPE specified and passed as kwargs)

        Parameters are in a flat nested dictionary, so "top.field1 =
        int:3" and "top.field2 = 'string2'" would map to

        >>> top = { "field1": 3, "field2" = 'string2' }

    :param dict kwargs: other args to the constructor

    :param dict scheme_map: (optional, default none) map of class
       names, so *NAME* can be mapped to *SOMEOTHERNAME*., eg:

       >>> scheme_map = {
       >>>     "shortclass": "some.module.someclass",
       >>>     "shortclass2": "some.othermodule.someclass2",
       >>>     ...
       >>> }


    :returns: object instance of the given class or tuple if alias

    Example:

    >>> commonl.factory("mymodule.myclass://somename?key=band&thing.d=dparam&thing.e=int:3")

    would return the result of calling::

       mymodule.myclass(somename, key = "band",
                        thing = { "d": "dparam", "e": 3 })


    >>> commonl.factory("d_c:?a.d=d3&a.e=4&p[]=dd&p[]=int:3~int:3")

    would call::

       d_c(a = {'d': 'd3', 'e': '4'}, p = ['dd', [3, 3]])


    Troubleshooting:

    - ValueError: Invalid IPv6 URL

      netloc  contains brackets, such as to parse::

        ttbl.pc.delay_til_device_spec_c://str!usb,deep_match,device_name:1-4\.[23],idVendor=0403,idProduct=6001,bInterfaceNumber=00?explicit=off

      this is because a netloc of with square brackets is assumed to be an IP address

      *Fix* n/a

      *Workaround* pass as named parameter (in the example, device_spec)

        ttbl.pc.delay_til_device_spec_c:?device_spec=usb,deep_match,device_name:1-4\.[23],idVendor=0403,idProduct=6001,bInterfaceNumber=00?explicit=off

    """

    if scheme_map == None:
        scheme_map = {}

    # scheme's can't contain _, which we use a lot in classes, so we
    # take - for that, because we can't have - in class names.

    # we can't use :// because we might have no hostnamespec
    scheme, rest = device_spec.split(":", 1)
    scheme = scheme_map.get(scheme, scheme)
    if "_" in scheme:
        scheme_patched = scheme.replace("_", "-")
        device_spec = scheme_patched + ":" + rest

    try:
        parsed_url = urllib.parse.urlparse(device_spec)
    except Exception as e:
        raise ValueError(f"can't parse '{device_spec}': {e}") from e

    # In the past we had to do this manually because urlparse would
    # get confused with all the colons in the password side

    # classname://
    scheme = parsed_url.scheme.replace("-", "_")
    if scheme == "alias":
        # [1:] -> remove leading / in path
        return ( parsed_url.netloc, parsed_url.path[1:] )
    elif '.' in scheme:
        # ensure the module is imported
        import importlib
        # a.b.c.d -> a.b.c
        modulename, classname_short = scheme.rsplit(".", 1)
        module = importlib.import_module(modulename)
    else:
        import __main__
        module = __main__
        classname_short = scheme
    class_type = getattr(module, classname_short)
    # is this a valid object? needs to derive from the right class
    if base_type and not issubclass(class_type, base_type):
        raise ValueError(
            f"class '{class_type}' does not derive from '{base_type}'")

    # we use qsl so we can do repeated parmeters without they being overriden, and like that we can do lists
    arguments = urllib.parse.parse_qsl(
        parsed_url.query,
        # if no value, this will be translated to bool True
        keep_blank_values = True,
        # set a reasonable limit to avoid errors or attacks
        max_num_fields = 30)
    # arguments looks like
    ## {
    ##    'parameter1': ['ddd'],
    ##    'parameter2': ['bool:true'],
    ##    'parameter3': ['int:3'],
    ##    'parameter4': ['']
    ## }
    parsed_kwargs = flat_kv_to_nested_casting(arguments)
    if parsed_url.path:
        parsed_kwargs['path'] = parsed_url.path

    # now instantiate; the first argument, the netloc we always pass
    # straight away as first arg; the others are passed as k=v
    parsed_args = []
    if parsed_url.netloc:
        # can't use value_from_str_casting(parsed_url.netloc) here
        # because when we specified a netwlork location such as
        # USERNAME:PASSWOR@SOMEWHERE, etc...it gets confusing
        parsed_args.append(
            value_from_str_casting(
                parsed_url.netloc, split_char = '!'))

    return class_type(
        *parsed_args,
        **parsed_kwargs,
        **kwargs)



def factory_from_specs(specs: dict, scheme_map: dict = None,
                       allowed: dict = None,
                       log = logging):
    """
    Create a list object based on their factory specs


    :param dict specs: dict keyed by a string of factory
      specifications, as specified by :func:`commonl.factory`

    :param dict scheme_map: (optional, default none) map of scheme
      names to class names; useful to shorten them in the specs, eg:

        >>> scheme_map = {
        >>>     "shortclass": "some.module.someclass",
        >>>     "shortclass2": "some.othermodule.someclass2",
        >>>     ...
        >>> }

    :param dict allowed: (optional, default none) dict of allowed
      specs that can be created, keyed by a (compiled) regex, value
      being a description.

        >>> allowed = {
        >>>     re.compile(r"^mymodule\.myclass://.*$"): "myclass is allowed",
        >>> }

    :param log: a logger to log the creation of the objects; default
      is the logging module
    """
    assert_dict_key_strings(specs, "driver specifications")
    impls = {}
    if allowed != None:
        count = -1
        for k, v in allowed.items():
            assert isinstance(k, re.Pattern), \
                f"allowed[{count}]: expected key as compiled regex of" \
                " factory URLs allowed; got {type(key)}"
            assert isinstance(v, str), \
                f"allowed[{count}]: expected string value; got {type(v)}"
    for name, spec in specs.items():
        # this takes a DRIVERNAME://ARG?PARAM1=VAL1...and instantiates
        # a driver from it
        if allowed:
            for spec_regex, description in allowed.items():
                if spec_regex.match(spec):
                    log.info(f"{name}: creating instance of {spec} allowed"
                             f" [{description}]")
                    break
            else:
                raise ValueError(
                    f"rejecting creation of {spec}: not in the allowed list")
        else:
            log.info(f"{name}: creating instance of {spec}")
        impls[name] = factory(spec, scheme_map = scheme_map)
        log.info(f"{name}: created '{impls[name]}' from {spec}")
    return impls



def field_needed(field, projections):
    """
    Check if the name *field* matches any of the *patterns* (ala
    :mod:`fnmatch`).

    :param str field: field name
    :param list(str) projections: list of :mod:`fnmatch` patterns
      against which to check field. Can be *None* and *[ ]* (empty).

    :returns str:
       - if *field* matches a pattern in *patterns*, return that pattern
       - if there are no projections, we assume yes and return *field*
       - *None* if the field should not be included
    """
    if projections:
        # there is a list of must haves, check here first
        for projection in projections:
            if fnmatch.fnmatch(field, projection):
                return projection	# we need this field
            # match projection a to fields a.[x.[y.[...]]]
            if field.startswith(projection + "."):
                return projection
        return None		# we do not need this field
    else:
        return field	# no list, have it



def dict_to_flat(d, projections = None, sort = True, empty_dict = False,
                 add_dict: bool = True):
    """Convert a nested dictionary to a sorted list of tuples *( KEY, VALUE )*

    The KEY is like *KEY[.SUBKEY[.SUBSUBKEY[....]]]*, where *SUBKEY*
    are keys in nested dictionaries.

    :param dict d: dictionary to convert

    :param list(str) projections: (optional) list of :mod:`fnmatch`
      patterns of flay keys to bring in (default: all)

    :param bool sort: (optional, default *True*) sort according to KEY
      name or leave the natural order (needed to keep the order of the
      dictionaries) -- requires the underlying dict to be a
      collections.OrderedDict() in older python versions.

    :param bool add_dict: (optional, default *True* for backwards
      compatibility) for each field that is a dictionary, append also
      the dictionary itself.

      eg: if *field.subfield* is a dict of *{ a: 1, b: 2 }*, it will add

      - field.subfield: { a: 1, b: 2 }
      - field.subfield.a: 1
      - field.subfield.b: 2

      This effectively generates a mixed view (flat and deep)

    :param bool empty_dict: (optional, default *False*) if adding
      dictionary values (see *add_dict*) add also empty dictionaries.

      eg: if *field.subfield* is *{}*, it will yield

      - field.subfield: {}

      If *False*, *field.subfield* will not be listed.

    :returns list: sorted list of tuples *KEY, VAL*

    """
    assert isinstance(d, collections.abc.Mapping)
    fl = []
    def _add(field_flat, val):
        if sort:
            bisect.insort(fl, ( field_flat, val ))
        else:
            fl.append(( field_flat, val ))

    # test dictionary emptiness with 'len(d) == 0' vs 'd == {}', since they
    # could be ordereddicts and stuff

    def __update_recursive(val, field, field_flat, projections = None,
                           depth_limit = 10, prefix = "  ", sort = True,
                           empty_dict = False):
        # Merge d into dictionary od with a twist
        #
        # projections is a list of fields to include, if empty, means all
        # of them
        # a field X.Y.Z means od['X']['Y']['Z']

        # GRRRR< has to dig deep first, so that a.a3.* goes all the way
        # deep before evaluating if keepers or not -- I think we need to
        # change it like that and maybe the evaluation can be done before
        # the assignment.

        if isinstance(val, collections.abc.Mapping):
            if len(val) == 0 and add_dict and empty_dict == True \
               and field_needed(field_flat, projections):
                # append an empty dictionary; do not append VAL --
                # why? because otherwise it might be modified later by
                # somebody else and modify our SOURCE dictionary, and
                # we do not want that.
                _add(field_flat, dict())
            elif depth_limit > 0:	# dict to dig in
                len_before = len(fl)
                for key, value in val.items():
                    __update_recursive(value, key, field_flat + "." + str(key),
                                       projections, depth_limit - 1,
                                       prefix = prefix + "    ",
                                       sort = sort, empty_dict = empty_dict)
                len_after = len(fl)
                # finally, add the field some.field.that.is.a.dict =
                # THEDICT it self; this allows doing things like
                # "'somestring' in some.field.that.is.a.dict"; we only
                # do it if this is a flattened dictionary, since
                # otherwise, it is already done
                #
                # Longer: when we are creating the flat version of a dictionary
                #
                # - A:
                #   - i:
                #     - x: 2
                #     - y: 4
                #
                # we were expanding as
                #
                # a.i.x: 2
                # a.i.y: 4
                # a: { i: { x: 2, y: 4 } }
                #
                # this adds
                #
                # a.i: { x: 2, y: 4 }
                #
                # so we have
                #
                # a.i.x: 2
                # a.i.y: 4
                # a.i: { x: 2, y: 4 }
                # a: { i: { x: 2, y: 4 } }
                #
                # Now, this check is messy -- we know we added fields
                # using the len_after/before checks, meaning deeper
                # than us there were things that checked the filters,
                # so they had to be added; then we also need to check
                # the field is required. -- note we do the checks from
                # most simple to most complex.
                if len_before < len_after \
                   and add_dict \
                   and '.' in field_flat \
                   and val \
                   and field_needed(field_flat, projections): \
                    _add(field_flat, val)

        elif field_needed(field_flat, projections):
            _add(field_flat, val)

    if len(d) == 0 and empty_dict == True:
        # empty dict, insert it if we want them
        # append an empty dictionary; do not append VAL --
        # why? because otherwise it might be modified later by
        # somebody else and modify our SOURCE dictionary, and
        # we do not want that.
        _add(field_flat, dict())
    for key, _val in d.items():
        __update_recursive(d[key], key, key, projections, 10, sort = sort,
                           empty_dict = empty_dict)

    return fl

def _key_rep(r, key, key_flat, val):
    # put val in r[key] if key is already fully expanded (it has no
    # periods); otherwise expand it recursively
    if '.' in key:
        # this key has sublevels, iterate over them
        lhs, rhs = key.split('.', 1)
        if lhs not in r:
            r[lhs] = collections.OrderedDict()
        elif not isinstance(r[lhs], dict):
            r[lhs] = collections.OrderedDict()

        _key_rep(r[lhs], rhs, key_flat, val)
    else:
        r[key] = val

def flat_slist_to_dict(fl):
    """
    Given a sorted list of flat keys and values, convert them to a
    nested dictionary

    :param list((str,object)): list of tuples of key and any value
      alphabetically sorted by tuple; same sorting rules as in
      :func:`flat_keys_to_dict`.

    :return dict: nested dictionary as described by the flat space of
      keys and values
    """
    # maintain the order in which we add things, we depend on this for
    # multiple things later on
    tr = collections.OrderedDict()
    for key, val in fl:
        _key_rep(tr, key, key, val)
    return tr


def flat_keys_to_dict(d):
    """
    Given a dictionary of flat keys, convert it to a nested dictionary

    Similar to :func:`flat_slist_to_dict`, differing in the
    keys/values being in a dictionary.

    A key/value:

    >>> d["a.b.c"] = 34

    means:

    >>> d['a']['b']['c'] = 34

    Key in the input dictonary are processed in alphabetical order
    (thus, key a.a is processed before a.b.c); later keys override
    earlier keys:

    >>> d['a.a'] = 'aa'
    >>> d['a.a.a'] = 'aaa'
    >>> d['a.a.b'] = 'aab'

    will result in:

    >>> d['a']['a'] = { 'a': 'aaa', 'b': 'aab' }

    The

    >>> d['a.a'] = 'aa'

    gets overriden by the other settings

    :param dict d: dictionary of keys/values
    :returns dict: (nested) dictionary
    """
    tr = {}

    for key in sorted(d.keys()):
        _key_rep(tr, key, key, d[key])

    return tr



def dict_get_by_key(d: dict, key, value,
                    eqf = operator.__eq__):
    """
    Given a dictionary of dictionaries, return the first level
    dictionary that has a key that matches a value

    :param dict key: a dictionary of dictionaries, eg:

      >>> d =  { 1: { "a": "1a", "b": "1b" }, 2: { "a": "2a", "b": "2b" }, }

    :param key: the key to match, eg:

       >>> key = "b"

    :param value: the value to match in the key, eg:

       >>> value = "2b"


    :param callable eq: (optional, defaults to equality) comparsion function

    :returns dict: subdictionary that contains a key that matches value, eg:

       >>> { "a": "2a", "b": "2b" }

    """
    for subd in d.values():
        if key in subd and eqf(subd[key], value):
            return subd
    return None




class tls_prefix_c(object):

    def __init__(self, tls, prefix):
        assert isinstance(tls, threading.local)
        assert isinstance(prefix, str)
        self.tls = tls
        # repr the prefix as bytes, so when we write there is no
        # conversion needed
        self.prefix = prefix.encode('utf-8')
        self.prefix_old = None

    def __enter__(self):
        self.prefix_old = getattr(self.tls, "prefix_c", b"")
        self.tls.prefix_c = self.prefix_old + self.prefix
        return self

    def __exit__(self, _exct_type, _exce_value, _traceback):
        self.tls.prefix_c = self.prefix_old
        self.prefix_old = None

    def __repr__(self):
        return getattr(self.tls, "prefix_c", None)


def data_dump_recursive(d, prefix = u"", separator = u".", of = sys.stdout,
                        depth_limit = 20):
    """
    Dump a general data tree to stdout in a recursive way

    For example:

    >>> data = [ dict(keya = 1, keyb = 2), [ "one", "two", "three" ], "hello", sys.stdout ]

    produces the stdout::

      [0].keya: 1
      [0].keyb: 2
      [1][0]: one
      [1][1]: two
      [1][2]: three
      [2]: hello
      [3]: <open file '<stdout>', mode 'w' at 0x7f13ba2861e0>

    - in a list/set/tuple, each item is printed prefixing *[INDEX]*

    - in a dictionary, each item is prefixed with it's key

    - strings and cardinals are printed as such

    - others are printed as what their representation as a string produces

    - if an attachment is a generator, it is iterated to gather the data.

    - if an attachment is of :class:`generator_factory_c`, the method
      for creating the generator is called and then the generator
      iterated to gather the data.

    - if *d* has an attribute called *__data_dump* and it is callable,
      it is considered to be a function that will return a dictionary
      keyed by string, kinda like __repr__ but structured.

      Rules: return a dict keyed by string; values have to be
      scalar (bool, int, float, str) or other dicts following the
      same rules

      This is meant to be easily representable for user reporting
      and/or debugging, so add fields only when they make sense

    See also :func:`data_dump_recursive_tls`

    :param d: data to print

    :param str prefix: prefix to start with (defaults to nothing)

    :param str separator: used to separate dictionary keys from the
      prefix (defaults to ".")

    :param :python:file of: output stream where to print (defaults to
      *sys.stdout*)

    :param int depth_limit: maximum nesting levels to go deep in the
      data structure (defaults to 10)
    """
    assert isinstance(prefix, str)
    assert isinstance(separator, str)
    assert depth_limit > 0, f"depth_limit: expected >0, got {depth_limit}"

    if isinstance(d, dict) and depth_limit > 0:
        if prefix.strip() != "":
            prefix = prefix + separator
        for key, val in sorted(d.items(), key = lambda i: i[0]):
            data_dump_recursive(val, prefix + str(key),
                                separator = separator, of = of,
                                depth_limit = depth_limit - 1)
    elif isinstance(d, (list, set, tuple)) and depth_limit > 0:
        # could use iter(x), but don't wanna catch strings, etc
        count = 0
        for v in d:
            data_dump_recursive(v, prefix + u"[%d]" % count,
                                separator = separator, of = of,
                                depth_limit = depth_limit - 1)
            count += 1
    # HACK: until we move functions to a helper or something, when
    # someone calls the generatory factory as
    # commonl.generator_factory_c, this can't pick it up, so fallback
    # to use the name
    elif isinstance(d, generator_factory_c) \
         or type(d).__name__ == "generator_factory_c":
        of.write(prefix)
        of.writelines(d.make_generator())
    elif isinstance(d, types.GeneratorType):
        of.write(prefix)
        of.writelines(d)
    elif isinstance(d, io.IOBase):
        # not recommended, prefer generator_factory_c so it reopens the file
        d.seek(0, 0)
        of.write(prefix)
        of.writelines(d)
    elif hasattr(d, "__data_dump__") and callable(d.__data_dump__):
        # this is like __repr__, but nested-dict oriented and with more detail
        data_dump = d.__data_dump__()
        for key, val in sorted(data_dump.items(), key = lambda i: i[0]):
            with tls_prefix_c(tls, str(key) + ": "):
                data_dump_recursive_tls(val, tls,
                                        separator = separator, of = of,
                                        depth_limit = depth_limit - 1)
    elif isinstance(d, bytes):
        # this might be a log file, so first try to see if we can
        # represent it as unicode, so it'll report more readable
        try:
            s = d.decode()
            # this will automatically do the line breaks
            of.writelines(s)
        except UnicodeDecodeError:
            # welp...
            of.write(prefix + ": " + mkutf8(d) + "\n")
    else:
        of.write(prefix + u": " + mkutf8(d) + u"\n")


_dict_print_dotted = data_dump_recursive	# COMPAT

def data_dump_recursive_tls(d, tls, separator = u".", of = sys.stdout,
                            depth_limit = 10):
    """
    Dump a general data tree to stdout in a recursive way

    This function works as :func:`data_dump_recursive` (see for more
    information on the usage and arguments). However, it uses TLS for
    storing the prefix as it digs deep into the data structure.

    A variable called *prefix_c* is created in the TLS structure on
    which the current prefix is stored; this is meant to be used in
    conjunction with stream writes such as
    :class:`io_tls_prefix_lines_c`.

    Parameters are as documented in :func:`data_dump_recursive`,
    except for:

    :param threading.local tls: thread local storage to use (as returned
      by *threading.local()*
    """
    assert isinstance(separator, str)
    assert depth_limit > 0

    if isinstance(d, dict):
        for key, val in sorted(d.items(), key = lambda i: i[0]):
            with tls_prefix_c(tls, str(key) + ": "):
                data_dump_recursive_tls(val, tls,
                                        separator = separator, of = of,
                                        depth_limit = depth_limit - 1)
    elif isinstance(d, (list, set, tuple)):
        # could use iter(x), but don't wanna catch strings, etc
        count = 0
        for v in d:
            with tls_prefix_c(tls, u"[%d]: " % count):
                data_dump_recursive_tls(v, tls,
                                        separator = separator, of = of,
                                        depth_limit = depth_limit - 1)
            count += 1
    # HACK: until we move functions to a helper or something, when
    # someone calls the generatory factory as
    # commonl.generator_factory_c, this can't pick it up, so fallback
    # to use the name
    elif isinstance(d, generator_factory_c) \
         or type(d).__name__ == "generator_factory_c":
        of.writelines(d.make_generator())
    elif isinstance(d, io.IOBase):
        # not recommended, prefer generator_factory_c so it reopens the file
        d.seek(0, 0)
        of.writelines(d)
    elif isinstance(d, types.GeneratorType):
        of.writelines(d)
    elif isinstance(d, bytes):
        # this might be a log file, so first try to see if we can
        # represent it as unicode, so it'll report more readable
        try:
            s = d.decode()
            # this will automatically do the line breaks
            of.writelines(s)
        except UnicodeDecodeError:
            # welp...
            of.write(mkutf8(d) + "\n")
    elif hasattr(d, "__data_dump__") and callable(d.__data_dump__):
        # this is like __repr__, but nested-dict oriented and with more detail
        data_dump = d.__data_dump__()
        for key, val in sorted(data_dump.items(), key = lambda i: i[0]):
            with tls_prefix_c(tls, str(key) + ": "):
                data_dump_recursive_tls(val, tls,
                                        separator = separator, of = of,
                                        depth_limit = depth_limit - 1)
    else:
        of.write(mkutf8(d) + u"\n")


class io_tls_prefix_lines_c(io.BufferedWriter):
    """
    Write lines to a stream with a prefix obtained from a thread local
    storage variable.

    This is a limited hack to transform a string written as::

      line1
      line2
      line3

    into::

      PREFIXline1
      PREFIXline2
      PREFIXline3

    without any intervention by the caller other than setting the
    prefix in thread local storage and writing to the stream; this
    allows other clients to write to the stream without needing to
    know about the prefixing.

    Note the lines yielded are unicode-escaped or UTF-8 escaped, for
    being able to see in reports any special character.

    Usage:

    .. code-block:: python

       import io
       import commonl
       import threading

       tls = threading.local()

       f = io.open("/dev/stdout", "w")
       with commonl.tls_prefix_c(tls, "PREFIX"), \
            commonl.io_tls_prefix_lines_c(tls, f.detach()) as of:

           of.write(u"line1\\nline2\\nline3\\n")

    Limitations:

      - hack, only works ok if full lines are being printed

    """
    def __init__(self, tls, *args, **kwargs):
        assert isinstance(tls, threading.local)
        io.BufferedWriter.__init__(self, *args, **kwargs)
        self.tls = tls
        self.data = u""

    def __write_line(self, s, prefix, offset, pos):
        # Write a whole (\n ended) line to the stream
        #
        # - prefix first
        # - leftover data since last \n
        # - current data from offset to the position where \n was
        #   (we print them escaping non-visible chars)
        # - newline (since the one in s was escaped)
        substr = s[offset:pos]
        io.BufferedWriter.write(self, prefix)
        if self.data:
            io.BufferedWriter.write(
                self, str_invisible_escape(self.data).encode('utf-8'))
            self.data = ""
        io.BufferedWriter.write(self, str_invisible_escape(substr).encode('utf-8'))
        io.BufferedWriter.write(self, "\n".encode('utf-8'))
        # flush after writing one line to avoid corruption from other
        # threads/processes printing to the same FD
        io.BufferedWriter.flush(self)
        return pos + 1

    def _write(self, s, prefix, acc_offset = 0):
        # write a chunk of data to the stream -- break it by newlines,
        # so when one is found __write_line() can write the prefix
        # first. Accumulate anything left over after the last newline
        # so we can flush it next time we find one.
        offset = 0
        if not isinstance(s, str):
            s = str(s)
        while offset < len(s):
            pos = s.find('\n', offset)
            if pos >= 0:
                offset = self.__write_line(s, prefix, offset, pos)
                continue
            self.data += s[offset:]
            break
        return acc_offset + len(s)

    def flush(self):
        """
        Flush any leftover data in the temporary buffer, write it to the
        stream, prefixing each line with the prefix obtained from
        *self.tls*\'s *prefix_c* attribute.
        """
        prefix = getattr(self.tls, "prefix_c", None)
        if prefix == None:
            io.BufferedWriter.write(
                self, str_invisible_escape(self.data).encode('utf-8'))
        else:
            # flush whatever is accumulated
            self._write(u"", prefix)
        io.BufferedWriter.flush(self)

    def write(self, s):
        """
        Write string to the stream, prefixing each line with the
        prefix obtained from *self.tls*\'s *prefix_c* attribute.
        """
        prefix = getattr(self.tls, "prefix_c", None)
        if prefix == None:
            io.BufferedWriter.write(self, s)
            return
        self._write(s, prefix, 0)

    def writelines(self, itr):
        """
        Write the iterator to the stream, prefixing each line with the
        prefix obtained from *self.tls*\'s *prefix_c* attribute.
        """
        prefix = getattr(self.tls, "prefix_c", None)
        if prefix == None:
            io.BufferedWriter.writelines(self, itr)
            return
        offset = 0
        data = None	# itr might be empty...and later we want to check
        for data in itr:
            offset = self._write(data, prefix, offset)
        if data:
            # if there was an iterator (sometimes we are called with
            # an empty one), if the last char was not a \n, the last
            # line won't be flushed, so let's flush it manually.
            # This is quite hackish but heck...otherwise there will be
            # leftovers in self.data and will accumulate to the next
            # line printed, that might have nothing to do with it.
            last_char = data[-1]
            if last_char != '\n':
                self._write("\n", prefix, 0)

def mkutf8(s):
    #
    # Python2 left over FIXME: see all the call sites and fix them
    #
    if isinstance(s, str):
        return s
    else:
        # represent it in unicode, however the object says
        return str(s)

#: Index of ASCII/Unicode points to be translated because they are
#: invisible by :func:`str_invisible_escape`.
str_invisible_table = [
    "\0",       #  0
    "<SOH>",    #  1
    "<\\x02|Ctrl-B>",    #  2
    "<ETX>",    #  3
    "<EOT>",    #  4
    "<ENQ>",    #  5
    "<ACK>",    #  6
    "\\a",       #  7
    "\\b",       #  8
    "\\t",       #  9
    "\\n",       #  10
    "\\v",       #  11
    "\\f",       #  12
    "\\r",       #  13
    "<SO>",     #  14
    "<SI>",     #  15
    "<DLE>",    #  16
    "<DC1>",    #  17
    "<DC2>",    #  18
    "<DC3>",    #  19
    "<DC4>",    #  20
    "<NAK>",    #  21
    "<SYN>",    #  22
    "<ETB>",    #  23
    "<CAN>",    #  24
    "<EM>",     #  25
    "<SUB>",    #  26
    "<ESC>",    #  27
    "<FS>",     #  28
    "<GS>",     #  29
    "<RS>",     #  30
    "<US>",     #  31
]

def str_invisible_escape(s):
    """
    Translate invisible characters into visible representations

    For example, if a string contains new line characters, they are
    replaced with *\\n*, or \0x30 with *<RS>*; translation table is
    defined by :data:`str_invisible_table`.

    :param str s: string to work on

    :returns str: translated string
    """
    if isinstance(s, bytes):
        _s = bytearray()
        for b in s:
            if b >= 0 and b < 0x20:	# printable chars
                _s.extend(bytes(str_invisible_table[b], 'ascii'))
            else:
                _s.append(b)
    else:
        _s = ""
        for c in s:
            b = ord(c)
            if b >= 0 and b < 0x20:	# printable chars
                c = str_invisible_table[b]
            _s += c
    return _s


class generator_factory_c(object):
    """
    Create generator objects multiple times

    Given a generator function and its arguments, create it when
    :func:`make_generator` is called.

    >>> factory = generator_factory_c(genrator, arg1, arg2..., arg = value...)
    >>> ...
    >>> generator = factory.make_generator()
    >>> for data in generator:
    >>>     do_something(data)
    >>> ...
    >>> another_generator = factory.make_generator()
    >>> for data in another_generator:
    >>>     do_something(data)

    generators once created cannot be reset to the beginning, so this
    can be used to simulate that behavior. It will also behave as an
    iterator by self-instantiating in the local thread context if used
    as an iterator:

    >>> import commonl
    >>> def s():
    >>>     return "hello, how are you?"
    >>> factory = commonl.generator_factory_c(s)
    >>> for data in factory:
    >>>     print(f"char {data}")


    :param fn: generator function
    :param args: arguments to the generator function
    :param kwargs: keyword arguments to the generator function
    """
    def __init__(self, fn, *args, **kwargs):
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.tls = threading.local()

    def __call__(self):
        """
        Create and return a generator
        """
        return self.fn(*self.args, **self.kwargs)

    def make_generator(self):
        """
        Create and return a generator
        """
        return self.fn(*self.args, **self.kwargs)

    def __iter__(self):
        # If we treat the factory as a generator, for simplicity in
        # some code, well, just create one in the local threading
        # context and return it
        if self.tls.generator == None:
            self.tls.generator = self.make_generator()
        return self.tls.generator.__iter__()


def file_iterator(filename, chunk_size = 4096):
    """
    Iterate over a file's contents

    Commonly used along with generator_factory_c to with the TCF
    client API to report attachments:

    :param int chunk_size: (optional) read blocks of this size (optional)

    >>> import commonl
    >>>
    >>> class _test(tcfl.tc.tc_c):
    >>>
    >>>   def eval(self):
    >>>     generator_f = commonl.generator_factory_c(commonl.file_iterator, FILENAME)
    >>>     testcase.report_pass("some message", dict(content = generator_f))

    """
    assert chunk_size > 0
    with io.open(filename, "rb") as f:
        while True:
            data = f.read(chunk_size)
            if not data:
                break
            yield data


def assert_list_of_strings(l, list_name, item_name):
    assert isinstance(l, ( tuple, list, set )), \
        "'%s' needs to be None or a list of strings (%s); got %s" % (
            list_name, item_name, type(l))
    count = -1
    for i in l:
        count += 1
        assert isinstance(i, ( str, collections.UserString )), \
            "items in '%s' needs to be strings (%s); got %s on #%d"  % (
                list_name, item_name, type(i), count)

def assert_list_of_types(l, list_name, item_name, item_types):
    assert isinstance(l, list), \
        "'%s' needs to be a list of items (%s) of types '%s'; got %s" % (
            list_name, item_name,
            ",".join(type(i).__name__ for i in item_types), type(l))
    count = -1
    for i in l:
        count += 1
        assert isinstance(i, item_types), \
            "items in '%s' needs to be %s (%s); got %s on #%d"  % (
                list_name, "|".join(i.__name__ for i in item_types),
                item_name, type(i), count)

def assert_none_or_list_of_strings(l, list_name, item_name):
    if l == None:
        return
    assert_list_of_strings(l, list_name, item_name)

def assert_dict_key_strings(d, d_name):
    """
    Assert a dictionary is keyed by strings
    """
    for k in d:
        assert isinstance(k, str), \
            "'%s' needs to be a dict keyed by string;" \
            " got a key type '%s'; expected string" % (d_name, type(k))

def assert_dict_of_strings(d, d_name):
    for k, v in d.items():
        assert isinstance(k, str), \
            "'%s' needs to be a dict of strings keyed by string;" \
            " got a key type '%s'; expected string" % (d_name, type(k))
        assert isinstance(v, str), \
            "'%s' needs to be a dict of strings keyed by string;" \
            " for key '%s' got a value type '%s'" % (d_name, k, type(v))

def assert_dict_of_ints(d, d_name):
    for k, v in d.items():
        assert isinstance(k, str), \
            "'%s' needs to be a dict of ints keyed by string;" \
            " got a key type '%s'; expected string" % (d_name, type(k))
        assert isinstance(v, int), \
            "'%s' needs to be a dict of ints keyed by string;" \
            " for key '%s' got a value type '%s'" % (d_name, k, type(v))


def assert_dict_of_types(d: dict, d_name: str, t: type):
    """
    Assert an object is a dictionary of values of a given type keyed by strings

    :param dict d: dictionary to verify; all keys have to be strings
      and all values of type *t*

    :param str d_name: name of the *d* object

    :param type t: type the values must meet
    :param tuple[type] t: list of valid types

    :raises: AssertionError if any requirement is not met
    """
    assert isinstance(t, type) or isinstance(t, tuple), \
        f"t: expected type, got {type(t)}"
    assert isinstance(d_name, str), \
        f"d_name: expected str, got {type(d_name)}"
    if isinstance(t, tuple):
        t_name = ','.join([ type(i).__name__ for i in t ])
    else:
        t_name = t.__name__
    assert isinstance(d, dict), \
        f"{d_name}: expect a dict of {t_name} keyed by string, got {type(d)}"
    for k, v in d.items():
        assert isinstance(k, str), \
            "'%s' needs to be a dict of %s keyed by string;" \
            " got a key type '%s'; expected string" % (d_name, t_name, type(k))
        assert isinstance(v, t), \
            "'%s' needs to be a dict of %s keyed by string;" \
            " for key '%s' got a value type '%s'" % (d_name, t_name, k, type(v))


macaddr_regex = re.compile(
    "(?P<n0>[0-9a-fA-F][0-9a-fA-F])"
    ":(?P<n1>[0-9a-fA-F][0-9a-fA-F])"
    ":(?P<n2>[0-9a-fA-F][0-9a-fA-F])"
    ":(?P<n3>[0-9a-fA-F][0-9a-fA-F])"
    ":(?P<n4>[0-9a-fA-F][0-9a-fA-F])"
    ":(?P<n5>[0-9a-fA-F][0-9a-fA-F])",
    re.IGNORECASE
)


def assert_macaddr(macaddr):
    assert macaddr_regex.match(macaddr) != None, \
        "invalid MAC address, has to match HH:HH:HH:HH:HH:HH," \
        " H being a hex digit"


def assert_none_or_dict_of_strings(d, d_name):
    if d == None:
        return
    assert_dict_of_strings(d, d_name)

#: List of known compressed extensions and ways to decompress them
#: without removing the input file
#:
#: To add more:
#:
#: >>> commonl.decompress_handlers[".gz"] = "gz -fkd"
decompress_handlers = {
    # keep compressed files
    ".gz": "gz -fkd",
    ".bz2": "bzip2 -fkd",
    ".xz": "xz -fkd",
}

def file_is_compressed(filename):
    assert isinstance(filename, str)
    basename, ext = os.path.splitext(filename)
    if ext not in decompress_handlers:	# compressed logfile support
        return filename, None
    return basename, ext

def maybe_decompress(filename, force = False):
    """
    Decompress a file if it has a compressed file extension and return
    the decompressed name

    If the decompressed file already exists, assume it is the
    decompressed version already and do not decompress.

    :param str filename: a filename to maybe decompress

    :params bool force: (optional, default *False*) if *True*,
      decompress even if the decompressed file already exists

    :returns str: the name of the file; if it was compressed. If it
      is *file.ext*, where *ext* is a compressed file extension, then
      it decompresses the file to *file* and returns *file*, without
      removing the original *file.ext*.

    The compressed extensions are registered in
    :data:`decompress_handlers`.

    """
    assert isinstance(filename, str)
    basename, ext = file_is_compressed(filename)
    if not ext:	# compressed logfile support
        return filename
    if force or not os.path.exists(basename):
        # FIXME: we need a lock in case we have multiple
        # processes doing this
        command = decompress_handlers[ext]
        subprocess.check_call(command.split() + [ filename ],
                              stdin = subprocess.PIPE)
    return basename


class dict_lru_c:
    """
    Way simple LRU dictionary with maximum size

    When getting, the entries get removed, so it kinda works like a FIFO

    :param int max_size: maximum number of entries in the dictionary;
      when putting a new one, older entries will be removed.
    """

    def __init__(self, max_size):
        assert isinstance(max_size, int)
        self.max_size = max_size
        self.cache = dict()


    def set(self, key, value):
        self.cache[key] = ( value, time.time() )
        if len(self.cache) > self.max_size:
            # lame LRU purge
            ts_earliest = time.time()
            key_earliest = None
            for key, ( value, ts ) in self.cache.items():
                if ts < ts_earliest:
                    ts_earliest = ts
                    key_earliest = key
            # there has to be one, otherwise, how did we get here past
            # the len check?
            del self.cache[key_earliest]

    def get_and_remove(self, key, default = None):
        """
        Get a value for a key

        Note this is a destructive get; we can get it only once and
        then it is deleted.
        """
        value, ts = self.cache.pop(key, ( None, None ) )
        return value

def cmdline_str_to_value(value):
    """
    Given a string describing a value from the command line, convert
    it to an scalar

    :params str value: value as read from the command line in the
      format *[FORMAT:]VALUE*, format being **i** for integer, **f**
      for float, **s** for string, **b** for bool; examples::

        i:33
        i:-33
        i:+33
        f:3.2
        f:-3.2
        f:+3.2
        b:true
        b:false
        s:somestring
        somestring

    :returns: value as int, float, bool or string
    """
    if not value:
        return value
    if value.startswith("i:"):
        return int(value[2:])
    if value.startswith("f:"):
        return float(value[2:])
    if value.startswith("b:"):
        val = value[2:]
        if val.lower() == "true":
            return True
        if val.lower() == "false":
            return False
        raise ValueError("value %s: bad boolean '%s' (true or false)"
                         % (value, val))
    if value.startswith("s:"):
        # string that might start with s: or empty
        return value[2:]
    return value

def str_cast_maybe(s):
    """
    If given a bytes string, convert to UTF-8; otherwise pass as is

    :param s: string of any type; if bytes, it will be encoded.
    :returns str: converted string
    """
    if isinstance(s, bytes):
        s.encode('utf-8')
    return s

def str_bytes_cast(s, like):
    """
    Convert a string (bytes or str) to be the same type as another one
    using UTF-8

    :param s: string or bytes to convert
    :param str|bytes|type like: another string (str or bytes) to serve
      as the destination type; can also be a type
    :returns: *s* converted into the same type as *like* using UTF-8
    """
    assert isinstance(s, (str, bytes))
    if isinstance(like, type):
        assert like in (str, bytes)
        dest_type = like
    else:
        assert isinstance(like, (str, bytes))
        dest_type = type(like)
    if isinstance(s, str):		# s is str
        if dest_type == str:	# like is is str, so nthing
            return s
        return s.encode('utf-8')	# ...like is bytes, encode s to bytes
    if dest_type == bytes:	    	# s is bytes
        return s		        # like is bytes, so nothing
    return s.decode('utf-8')		# ... like is str, so decode s to str


def removeprefix(s, prefix):
    """
    Remove a prefix from a string

    :param s: string
    :param prefix: prefix to remove
    :returns: the string with the prefix removed
    """
    if hasattr(s, "removeprefix"):
        # python >= 3.9
        return s.removeprefix(prefix)
    if s.startswith(prefix):
        return s[len(prefix):]
    return s


class late_resolve_realpath(str):
    """
    Given a file (symlink or others), resolve it to the file it points
    to when we are trying to use it.

    :param str name: file path

    When converting to a string (and only when doing that) the file
    will be resolved to what it is (eg: symlinks will be resolved,
    etc).
    """
    def __init__(self, name):
        self.name = name

    def __str__(self):
        return os.path.realpath(self.name)


def _sysfs_read(filename):
    try:
        with open(filename) as fr:
            return fr.read().strip()
    except IOError as e:
        if e.errno != errno.ENOENT:
            raise


class late_resolve_usb_path_by_serial(str):
    """
    Given a USB serial number, resolve it to a USB path only when we
    are trying to use it.

    :param str serial_number: USB Serial Number

    When converting to a string (and only when doing that) it will be
    resolved to a USB path. If no such USB device is present, *None*
    will be returned; otherwise, something like:

      */sys/bus/usb/devices/1-3.4.3.4*
    """
    def __init__(self, serial_number):
        assert isinstance(serial_number, str)
        self.serial_number = serial_number

    def __str__(self):
        # Look for the serial number, kinda like:
        #
        ## $ grep -r YK18738 /sys/bus/usb/devices/*/serial
        ## /sys/bus/usb/devices/1-3.4.3.4/serial:YK18738
        for fn_serial in glob.glob("/sys/bus/usb/devices/*/serial"):
            serial = _sysfs_read(fn_serial)
            if serial == self.serial_number:
                devpath = os.path.dirname(fn_serial)
                if not os.path.isdir(devpath):
                    break
                return devpath

        return None


def rpyc_connection(hostname = None, port = None,
                    username = None, password = None,
                    spec = None,
                    mode: str = None, tag = None):
    """
    :param str mode: (optional, default *ssh*) connection mode:

      - zerodeploy
      - ssh
      - direct

      if *None*, defaults to what the environment variables
      RPYC_<TAG>_MODE or RPYC_MODE say, otherwise defaults to *ssh*.

    System Setup
    ^^^^^^^^^^^^

    Python packages needed:

    - rpyc
    - plumbum
    - paramiko

    Tips
    ^^^^

    https://rpyc.readthedocs.io/en/latest/docs/howto.html

    Redirecting remote's stdout and stderr locally

    >>> import sys
    >>> c.modules.sys.stdout = sys.stdout
    >>> c.execute("print('Hello World')")

    TODO/FIXME
    ^^^^^^^^^^

    - use ttbd as a tunnel provider and the TCF cookie

    - implement USERNAME:PASSWORD@HOSTNAME:PORT

      how to spec the SSH port vs the RPYC port?
    """
    # fake lazy import
    try:
        import rpyc
        import rpyc.utils.zerodeploy
        import rpyc.core.stream
        import plumbum.machines.paramiko_machine
        import plumbum
    except ImportError:
        tcfl.tc.tc_global.report_blck(
            "MISSING MODULES: install them with:"
            " pip install --user plumbum rpyc")
        raise

    assert hostname == None or isinstance(hostname, str)
    if mode == None:
        mode = os.environ.get("RPYC_MODE", "ssh")
    assert mode in ( "zerodeploy", "ssh", "direct" )

    spec = ""
    if not hostname:
        hostname = "localhost"
    if not username:
        username = os.environ.get('RPYC_USERNAME', None)
    if username:
        spec += username + "@"
    spec += hostname
    if port:
        spec += ":" + str(port)
    if not password:
        password = os.environ['RPYC_SSHPASS']

    if mode == "zerodeploy":
        machine = plumbum.machines.paramiko_machine.ParamikoMachine(
            hostname, user = username, password = password)
        server = rpyc.utils.zerodeploy.DeployedServer(machine)
        connection = server.classic_connect()
    elif mode == "ssh":
        machine = plumbum.machines.paramiko_machine.ParamikoMachine(
            hostname, user = username, password = password)
        # ParamikoMachine has no tunnel, so use a stram -- copied
        # from rpyc.utils.zerodeploy
        connection = rpyc.utils.classic.connect_stream(
            rpyc.core.stream.SocketStream(machine.connect_sock(port)))
    elif mode == "connect":
        # passwordless
        connection = rpyc.classic.connect(hostname, port = port)
    else:
        assert()
    return connection


def rpyc_compress_dnload_file(remote, remote_name, local_name = None):
    try:
        # fake lazy import
        import rpyc.utils.classic
    except ImportError:
        tcfl.tc.tc_global.report_blck(
            "MISSING MODULES: install them with:"
            " pip install --user plumbum rpyc")
        raise
    if local_name == None:
        local_name = remote_name + ".xz"
    # Compress the file to download it (way faster!)
    remote_subprocess = remote.modules['subprocess']
    remote_subprocess.run([ "xz", "-9f", remote_name ])
    rpyc.utils.classic.download(remote,
                                remote_name + ".xz",
                                local_name)

def buildah_image_create(image_name, dockerfile_s, maybe = True,
                         timeout = 20, capture_output = True,
                         extra_volume_maps: dict = None):
    """Build a container image using buildah

    :param dict extra_volume_maps: (optional) dictionary of volumes to
      map to build the container image with *-v* in the format::

        { SOURCEPATH: DESTPATH[:MAPFLAGS] }

      This is usually done to pass volumes in the host to the
      container, so that every DESTPATH will be showing in the
      container, but actually giving access to SOURCEPATH in the host.

      For MAPFLAGS meaning, see *buildah* and *podman* documentation
      for the *-v* command line option.

      WARNING!! This might give write access from the container to the
      host, use carefully.

      Example to add DNF cache shared amongs the build instances:

      >>> { "/var/dnf/cache": "/var/tmp/ttbd.dnf.cache" }

    :returns tuple(bool, subprocess.CompletedProcess): If bool is
      *True* if the image was built, *False* if not because it already
      existed.  If built, also return the
      :class:`subprocess.CompletedProcess` which contains return arg
      info and output.

    FIXME: add --annotation cfg_hash so we can always refresh them
    based on the config file -> if it changes
    """
    if extra_volume_maps == None:
        extra_volume_maps = {}
    else:
        assert_dict_of_strings(extra_volume_maps, "volume")
    if maybe:
        # since this can take a while, if we see it already exists, we
        # don't redo it
        p = subprocess.run(
            [ "buildah", "images", "--format", "{{.Name}}" ],
            capture_output = True, check = True, timeout = 5,
            text = 'utf-8')
        if image_name in p.stdout:
            return ( False, None )

    with tempfile.NamedTemporaryFile() as f:
        # see ttbl.power.daemon_c
        f.write(dockerfile_s.encode('utf-8'))
        f.flush()
        cmdline = [ "buildah", "bud", "--pull=true" ]
        for k, v in extra_volume_maps.items():
            cmdline += [ "-v", f"{k}:{v}" ]
        cmdline += [ "-f", f.name, "-t", image_name ]
        p = subprocess.run(
            cmdline,
            check = True,
            capture_output = capture_output,
            text = 'utf-8',
            timeout = timeout)
        return ( True, p )



class fsdb_c(object):
    """
    This is a very simple key/value flat database

    - sets are atomic and forcefully remove existing values
      Users rely on this to be able not to lock
    - values are just strings
    - value are limited in size to 1K
    - if a field does not exist, its value is *None*

    The key space is flat, but with a convention to support mapping a
    nested dictionary, see *nested flat keyspace*.

    This will be used to store data for each target; for implemntation
    examples, look at :class:`commonl.fsdb_symlink_c`.

    **Nested flat keyspace**

    This is a key naming convention that uses periods dividing
    fields (referred to as *nested flat keyspace*), so that:

      l['a.b.c'] = 3

    is the equivalent to:

      l['a']['b']['c'] = 3

    this is useful to support easily extracting values in both ways
    (flat and nested) while not having to deal with subfields in the
    implementation of the database storage.

    When using *nested flat* keyspace (by default enabled), every set
    operation will check for keyspace consistency:

    - setting field a.b.c will ensure a and a.b are not scalars and
      unset them if so, so a is a dictionary that contains b that
      contains c

    - setting field a.b.c will ensure any field a.b.c.* is removed,
      since now a.b.c is an scalar and thus can't have subfields

    This can be time consuming depending on the number of fields being
    set (felt at the thousands), so use :meth:`set_keys` to set in bulk.

    FIXME:

    - introduce an official method set_last_mtime()

    - move most of the frontend implementation details in class fsdb_c
      (eg the ones handling nested_flat_keyspace) here
    """
    class exception(Exception):
        pass

    def keys(self, pattern = None):
        """
        List the fields/keys available in the database

        :param str pattern: (optional) pattern against the key names
          must match, in the style of :mod:`fnmatch`. By default, all
          keys are listed.

        :returns list: list of keys
        """
        raise NotImplementedError

    def get_as_slist(self, *patterns):
        """
        Return a sorted list of tuples *(KEY, VALUE)* available in the
        database.

        :param list(str) patterns: (optional) list of patterns of fields
          we must list in the style of :mod:`fnmatch`. By default, all
          keys are listed.

        :returns list(str, str): list of *(KEY, VALUE)* sorted by
          *KEY* (so *a.b.c*, representing *['a']['b']['c']* goes
          after *a.b*, representing *['a']['b']*).
        """
        raise NotImplementedError

    def get_as_dict(self, *patterns):
        """
        Return a dictionary of *KEY/VALUE* available in the
        database.

        :param str pattern: (optional) pattern against the key names
          must match, in the style of :mod:`fnmatch`. By default, all
          keys are listed.

        :returns dict: keys and values in dictionary form
        """
        raise NotImplementedError

    def set(self, key, value, force = True,
            nested_flat_keyspace: bool = True,
            _keys_index: dict = None):
        """
        Set a value for a key in the database unless *key* already exists

        :param str key: name of the key to set

        :param str value: value to store; *None* to remove the field;
          only *string*, *integer*, *float* and *boolean* types

        :param bool force: (optional; default *True*) if *key* exists,
          force the new value

        :param bool nested_flat_keyspace: (optional; default *True*)
          enable nested flat keyspace (see :class:`fsdb_c`).

        :return bool: *True* if the new value was set correctly;
          *False* if *key* already exists and *force* is *False*.

        *This is an atomic operation* with regard to calls to
        :meth:`get` on this or other processes.
        """
        assert isinstance(value, (NoneType, str, int, float, bool)), \
            f"value must be None, str, int, float, bool; got {type(value)}"


    def get(self, key, default = None):
        """
        Return the value stored for a given key

        :param str key: name of the key to retrieve

        :param str default: (optional) value to return if *key* is not
          set; defaults to *None*.

        :returns str: value associated to *key* if *key* exists;
          otherwise *default*.
        """
        raise NotImplementedError

    @staticmethod
    def create(cache_dir):
        """
        Create with the right type for the host OS

        Same params as :class:`fsdb_symlink_c`

        Note there are catchas for atomicity; read the docs for:

        - :class:`fsdb_symlink_c`
        - :class:`fsdb_file_c`
        """
        if sys.platform in ( 'linux', 'macos' ):
            return fsdb_symlink_c(cache_dir)
        else:
            return fsdb_file_c(cache_dir)


class fsdb_symlink_c(fsdb_c):
    """
    This implements a database by storing data on the destination
    argument of a Unix symbolic link

    Creating a symlink, takes only one atomic system call, which fails
    if the link already exists. Same to read it. Thus, for small
    values, it is very efficient.
    """
    class invalid_e(fsdb_c.exception):
        pass

    def __init__(self, dirname, use_uuid = None, concept = "directory"):
        """
        Initialize the database to be saved in the give location
        directory

        :param str location: Directory where the database will be kept
        """
        if not os.path.isdir(dirname):
            raise self.invalid_e("%s: invalid %s"
                                 % (os.path.basename(dirname), concept))
        if not os.access(dirname, os.R_OK | os.W_OK | os.X_OK):
            raise self.invalid_e("%s: cannot access %s"
                                 % (os.path.basename(dirname), concept))

        if use_uuid == None:
            self.uuid = mkid(str(id(self)) + str(os.getpid()))
        else:
            self.uuid = use_uuid

        self.location = dirname

    def _raw_valid(self, location):
        return os.path.islink(location)

    def _raw_read(self, location):
        # we default to bytes so we return bytes
        value = os.readlink(location.encode())
        if value[0:2] == b"x:":	# see _raw_write
            value = codecs.decode(value, encoding = "quopri")
        return value

    def _raw_write(self, location, value):
        try:
            if value[0:2] == b"x:":
                # when doing x: (bytes) we might have NULLs and nasty
                # stuff, and symlink targets might not take it so
                # well, so encode them with quoted printable, so we
                # still can easily see some basic stuff to debug
                value = codecs.encode(value, encoding = "quopri")
            os.symlink(value, location)
        except OSError as e:
            # symlinks have a size limit
            if e.errno == errno.ENAMETOOLONG:
                raise AssertionError(
                    f"{location}: can't store too large value of" \
                    f" size {len(value)}") \
                    from e
            raise

    def _raw_unlink(self, location):
        os.unlink(location)

    def _raw_rename(self, location_new, location):
        os.replace(location_new, location)

    @staticmethod
    def _key_quote(key):
        return urllib.parse.quote(
            key, safe = '-_ ' + string.ascii_letters + string.digits)

    def _location_get_raw(self, key):
        return os.path.join(self.location, key)

    def _location_get(self, key):
        key_quoted = self._key_quote(key)
        return key_quoted, self._location_get_raw(key_quoted)

    def keys(self, pattern = None):
        l = []
        for _rootname, _dirnames, filenames_raw in os.walk(self.location):
            filenames = []
            for filename_raw in filenames_raw:
                if filename_raw.endswith("##field_creation##"):
                    location = os.path.join(self.location, filename_raw)
                    try:	# is this a leftover creation file?
                        st_info = os.stat(location)
                        mtime_age = time.time() - st_info.st_mtime
                        if mtime_age > 0 and mtime_age > 30:
                            # there is no way one of these files can be more
                            # than a 30s old, so this means it's a leftover,
                            # let's clean it up. We use logging.error because
                            # fsdb_c.get_unlocked() errors, so we always see
                            # both messages
                            logging.error("WARNING: DB %s field %s: removing dead"
                                          " creation field", self.location, filename_raw)
                            self._raw_unlink(location)
                            continue
                    except FileNotFoundError:
                        continue
                # need to filter with the unquoted name...
                filename = urllib.parse.unquote(filename_raw)
                if pattern == None or fnmatch.fnmatch(filename, pattern):
                    if self._raw_valid(os.path.join(self.location, filename_raw)):
                        l.append(filename)
        return l

    def get_as_slist(self, *patterns):
        fl = []
        for _rootname, _dirnames, filenames_raw in os.walk(self.location):
            filenames = {}
            for filename in filenames_raw:
                filenames[urllib.parse.unquote(filename)] = filename
            if patterns:	# that means no args given
                use = {}
                for filename, filename_raw in filenames.items():
                    if field_needed(filename, patterns):
                        use[filename] = filename_raw
            else:
                use = filenames
            for filename, filename_raw in use.items():
                if self._raw_valid(os.path.join(self.location, filename_raw)):
                    bisect.insort(fl, ( filename, self._get_raw(filename_raw) ))
        return fl

    def get_as_dict(self, *patterns):
        d = {}
        for _rootname, _dirnames, filenames_raw in os.walk(self.location):
            filenames = {}
            for filename in filenames_raw:
                filenames[urllib.parse.unquote(filename)] = filename
            if patterns:	# that means no args given
                use = {}
                for filename, filename_raw in filenames.items():
                    if field_needed(filename, patterns):
                        use[filename] = filename_raw
            else:
                use = filenames
            for filename, filename_raw in use.items():
                if self._raw_valid(os.path.join(self.location, filename_raw)):
                    d[filename] = self._get_raw(filename_raw)
        return d


    def set(self, key, value, force = True,
            nested_flat_keyspace: bool = True,
            _keys_index: dict = None):
        # escape out slashes and other unsavory characters in a non
        # destructive way that won't work as a filename
        key_orig = key
        key, location = self._location_get(key)
        if value != None:
            # the storage is always a string, so encode what is not as
            # string as T:REPR, where T is type (b boolean, n number,
            # s string) and REPR is the textual repr, json valid
            if isinstance(value, bool):
                # do first, otherwise it will test as int
                # str first so we get True/False
                value = b"b:" + str(value).encode()
            elif isinstance(value, numbers.Integral):
                # sadly, this looses precission in floats. A lot
                value = b"i:%d" % value
            elif isinstance(value, numbers.Real):
                # sadly, this can loose precission in floats--FIXME:
                # better solution needed
                value = b"f:%.10f" % value
            elif isinstance(value, str):
                # take care of special strings that might look like
                # our formatting, escape them
                if value.startswith("i:") \
                   or value.startswith("f:") \
                   or value.startswith("b:") \
                   or value.startswith("s:") \
                   or value == "":
                    value = b"s:" + value.encode()
                else:
                    value = b"s:" + value.encode()
            elif isinstance(value, bytes):
                value = b"x:" + value
            else:
                raise ValueError("can't store value of type %s" % type(value))
        if value == None:
            # note that we are setting None (aka: removing the value)
            # we also need to remove any "subfield" -- KEY.a, KEY.b
            try:
                self._raw_unlink(location)
            except OSError as e:
                if e.errno != errno.ENOENT:
                    raise
            if nested_flat_keyspace:
                self._keys_cleanup(key, all_keys_index = _keys_index)
            return True	# already wiped by someone else
        if force == False:
            try:
                self._raw_write(location, value)
            except OSError as e:
                if e.errno != errno.EEXIST:
                    raise
                # ignore if it already exists
                return False
            if nested_flat_keyspace:
                self._keys_cleanup(key, all_keys_index = _keys_index)
            return True

        # New location, add a unique thing to it so there is no
        # collision if more than one process is trying to modify at
        # the same time; they can override each other, that's ok--the
        # last one wins.
        #
        # NOW: this implements an atomicity vs the get operation since
        # a getter in any other process will always see the data
        # consistently written, either the old data or the new data,
        # but never half.
        if nested_flat_keyspace:
            self._keys_cleanup(key, all_keys_index = _keys_index)
        # we use ## because we always URL encode fieldnames, so there
        # is no way we'll see a raw # in the field name -- this makes
        # it easy to catch and won't conflict
        location_new = f"{location}-{os.getpid()}-{threading.get_ident()}##field_creation##"
        rm_f(location_new)
        self._raw_write(location_new, value)
        self._raw_rename(location_new, location)
        return True



    def _mkindex(self, all_keys):
        # takes a list of keys and generates a multi-level index using
        # a dictionary; note the leafs have a {} to mark them as an
        # scalar; the rest of the code uses this
        #
        # a.b.c, a.c, a.c.d, c.d.e, g.e.w, a.b
        #
        # ->
        # a {
        #     b {
        #          c {}
        #     }
        #     c {
        #         d {}
        #     }
        # }
        # c {
        #     d {
        #         e {
        #     }
        # }
        # g {
        #     e {
        #          w {}
        #     }
        # }
        #
        d = dict()
        for key in all_keys:
            parts = key.split(".")
            d_itr = d
            for part in parts:
                d_itr = d_itr.setdefault(part, {})
        return d



    def _superkey_cleanup_recurse(self, key_partl, keys_index, acc):
        # cleanup the space superkey space recursively
        #
        # see _keys_cleanup()
        #
        # key: field subfield subsubfield subsubsubfield subsubsubsubfield
        #
        # - key_partl: list of key parts still missing to clean up
        #              [ subsubfield,  subsubsubfield ]
        # - key_index: part of the key index that applies to acc
        #              { 'subsubfield': { 'subsubfield': {} } }
        # - acc: list of key parts we have already recursed on
        #              [ 'field', 'subfield' ]
        #
        # So this ensures field.subfield is a scalar, but only if it
        # turns out is in the index, because that means we have
        # subfield for it.
        if not key_partl:
            return

        part = key_partl[0]
        keyl = acc + [ part ]
        if part in keys_index.keys():
            key = ".".join(keyl)
            # False -> clean only field.subfield
            self.set(key, None, nested_flat_keyspace = False)
            self._superkey_cleanup_recurse(
                key_partl[1:], keys_index.get(part, {}), keyl)



    def _keys_cleanup(self, key, all_keys_index = None):
        #
        # Clean up the key space around *key* for it to be congruent
        # with the nested flat keyspace.
        #
        #
        # when we set (to a scalar or None) key some.field.subfield,
        # we need to:
        #
        # - ensure some and some.field are not escalars (so we set
        #   them to None)
        #
        # - remove some.field.subfield.*, since now some.field.subfield
        #   is an scalar, so it can't have values under it
        #
        # Now, when setting multiple keys, this might be a constly
        # operation, since it's O(N*M), where M is how many
        # some.field.subfield*s are there.
        #
        # Ef: disks.disk0.bus.lola
        #
        # Delete
        # disks
        # disks.disk0
        # disks.disk0.bus
        # disks.disk0.bus.lola.*
        #
        # We use the key index, which is a generated by _mkindex as a
        # dictionary of fields; eg; for some.field.subfield it'd be
        #
        # { 'some': { 'field': { 'subfield': {} } } }
        #
        # but for all the fields in the database; this we use to
        # optimize where to look instead of scanning the whole list of
        # fields. Note the empty {} for a scalar field
        # (some.field.subfield is an scalar vs a container of other
        # fields).

        # If we are passed no index, we build our own; otherwise we
        # take the shared ones (this is used by set_keys() to optimize
        if all_keys_index == None:
            all_keys_index = self._mkindex(self.keys())

        partl = key.split('.')
        # first ensure all the super keys (disks, disks.disk0,
        # disks.disk0.bus) are escalars --
        # skip the last part (eg: .lola), since this is the one we are setting
        self._superkey_cleanup_recurse(partl[:-1], all_keys_index, [])

        # now  ensure all the subkeys (disks.disk0.bus.lola.*) are wiped
        # because if yo set disks.disk0.bus.lola to scalar, there
        # can't be subdictionaries
        key_index = all_keys_index
        keyl = []
        for part in partl:
            keyl.append(part)
            key_index = key_index.get(part, None)
            if key_index == None:
                return

        def _subkey_space_remove(subkeyl, key_index):
            for subkey_part, _subkey_index in key_index.items():
                _subkeyl = subkeyl + [ subkey_part ]
                _subkey = ".".join(_subkeyl)
                self.set(_subkey, None, nested_flat_keyspace = False)
                if _subkey_index:
                    _subkey_space_remove(_subkeyl, _subkey_index)
            key_index.clear()

        _subkey_space_remove(partl, key_index)



    def set_keys(self, key_list, force = True,
                 nested_flat_keyspace: bool = True):
        """
        Set multiple keys/values

        :param list key_list: list of tuples *(key, value)*

        :param bool force: see :meth:`set`

        :param bool nested_key_space: (optional; default *True*) keep
          the keys organized in a flat nested key space.

          This ensures some cleanup in the key space is done that
          allows mapping nested dictionaries to flat key/values

        Note this version optimizes the cleaning up of key space
        """

        if nested_flat_keyspace:
            # because we'll set multiple fields, generate this index
            # only on the first run and use it for them all--this cuts
            # a lot of time
            all_keys_index = self._mkindex(set(self.keys()))
        else:
            all_keys_index = None

        # We could paralellize, but some environments *flask* cough
        # when we use concurrent, etc...
        for key, value in sorted(key_list, key = lambda t: t[0]):
            self.set(key, value, force = force,
                     nested_flat_keyspace = nested_flat_keyspace,
                     _keys_index = all_keys_index)



    def _get_raw(self, key, default = None):
        location = self._location_get_raw(key)
        try:
            value = self._raw_read(location)
            # if the value was type encoded (see set()), decode it;
            # otherwise, it is a string
            if value.startswith(b"i:"):
                return json.loads(value[2:])
            if value.startswith(b"f:"):
                return json.loads(value[2:])
            if value.startswith(b"b:"):
                val = value[2:]
                if val == b"True":
                    return True
                if val == b"False":
                    return False
                raise ValueError("fsdb %s: key %s bad boolean '%s'"
                                 % (self.location, key, value))
            if value.startswith(b"x:"):
                # raw byes string
                return value[2:]
            if value.startswith(b"s:"):
                # string that might start with s: or empty
                return value[2:].decode()
            return value.decode()	# other string
        except OSError as e:
            if e.errno == errno.ENOENT:
                return default
            raise


    def get(self, key, default = None):
        # escape out slashes and other unsavory characters in a non
        # destructive way that won't work as a filename
        return self._get_raw(self._key_quote(key), default = default)


class fsdb_file_c(fsdb_symlink_c):
    """
    In filesystem quick database, but with files instead of symlinks

    In Linux, with symlinks, this was a very good idea -- in
    Windows...well, let's see it doesn't work so well. But this will
    cut it until Windows1x? where apparently symlinks are saner.

    Now, this is not fully atomic, but it tries to be at the name
    level. It is not meant to be a bomb-proof atomic database--it cuts
    it to have multiple processes/threads waiting to the same area of
    disk and if you lock on top (using :mod:`lockfile`), then you
    should achieve better atomicity.
    """

    # note the data is written as a string, since that's what we do
    # with symlinks, so we can just open in default, text mode

    def _raw_valid(self, location):
        return os.path.isfile(location)

    def _raw_read(self, location):
        with open(location, "rb") as f:
            return f.read()

    def _raw_write(self, location, value):
        with open(location, "xb") as f:
            f.write(value)

    def _raw_unlink(self, location):
        os.unlink(location)

    def _raw_rename(self, location_new, location):
        os.replace(location_new, location)


def retry_cb_tries(ExceptionToCheck,
                   tries: int = 4, delay: float = 3, backoff: float = 1,
                   header: str = None,
                   logger: logging.Logger = None):
    """
    Retry/Circuit-Breaker decorator -- circuit-break after X tries
    with optional backoff


    Usage example:

    >>> def run_online(target):
    >>>
    >>>     top_tries = 4
    >>>
    >>>     @retry_cb_tries(subprocess.SubprocessError, tries = top_tries,
    >>>                     header = "ping: ", logger = target.report_info)
    >>>     def _ping(target, ipv4_addr):
    >>>         subprocess.check_output([ "ping", "-c", "3", ipv4_addr ],
    >>>                                 stderr = subprocess.STDOUT, timeout = 5)
    >>>         target.report_pass(f"NUC {ipv4_addr} pings online")
    >>>
    >>>     ipv4_addr = target.kws['ipv4_addr']
    >>>     try:
    >>>         _ping(target, ipv4_addr)
    >>>     except subprocess.TimeoutExpired as e:
    >>>         raise tcfl.fail_e(
    >>>             f"NUC {ipv4_addr} is not online after {top_tries} tries") from e



    :param ExceptionToCheck: the exception to check. may be a tuple of
        exceptions to check

    :param int tries: number of times to try (not retry) before giving up

    :param float delay: initial delay between retries in seconds

    :param float backoff: backoff multiplier e.g. value of 2 will
        double the delay each retry

    :param callable logger: logging function to use for warnings on retry

    References:
    - https://www.saltycrane.com/blog/2009/11/trying-out-retry-decorator-python/
    - http://wiki.python.org/moin/PythonDecoratorLibrary#Retyr

    """
    def deco_retry(f):

        @functools.wraps(f)
        def f_retry(*args, **kwargs):
            mtries, mdelay = tries, delay
            while mtries > 1:
                try:
                    return f(*args, **kwargs)
                except ExceptionToCheck as e:
                    if mdelay <= 0:
                        logger(f"{header}retrying due to exception: {e}")
                        pass
                    if logger:
                        logger(f"{header}retrying in {mdelay} seconds"
                               f" due to exception {type(e).__name__}: {e}")
                    time.sleep(mdelay)
                    mtries -= 1
                    mdelay *= backoff
            return f(*args, **kwargs)

        return f_retry  # true decorator

    return deco_retry
