"""Process-local guard for offline diagnostics, without system/network changes."""
from pathlib import Path
import socket
import sys


def install_offline_guard():
    attempts = []
    production_data = Path(__file__).resolve().parents[1]/'data'

    def guard(event, args):
        if event == 'socket.getaddrinfo' or (event in ('socket.connect','socket.bind','socket.sendto')
                                           and args[0].family in (socket.AF_INET,socket.AF_INET6)):
            attempts.append(event)
            raise RuntimeError('Network disabled during offline evaluation')
        if event == 'open' and isinstance(args[0],(str,bytes)):
            value = args[0].decode() if isinstance(args[0],bytes) else args[0]
            if Path(value).resolve().is_relative_to(production_data):
                raise RuntimeError('Production data access disabled')
    sys.addaudithook(guard)
    return attempts
