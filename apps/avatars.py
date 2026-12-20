"""Small authenticated avatar downloads with pinned public addresses."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import ipaddress
import re
import socket
from threading import BoundedSemaphore
import time
from urllib.parse import quote, urlsplit

from apps.bot.telegram_api import TelegramApi
from apps.network_deadline import addresses as resolve_addresses, DNS_TIMEOUT_SECONDS, SocketDeadline
from apps.worker.media import _PinnedConnection, _remaining

MAX_BYTES = 512 * 1024


def valid_x_avatar_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    try:
        url = urlsplit(value)
        return (url.scheme == 'https' and url.hostname == 'pbs.twimg.com' and url.port in (None,443)
                and not url.username and not url.password and not url.fragment
                and url.path.startswith('/profile_images/') and not any(ord(c)<33 or ord(c)==127 for c in value))
    except ValueError:
        return False


def image_type(data, header):
    signatures = [(b'\xff\xd8\xff','image/jpeg'),(b'\x89PNG\r\n\x1a\n','image/png'),(b'GIF87a','image/gif'),(b'GIF89a','image/gif')]
    kind = next((mime for prefix,mime in signatures if data.startswith(prefix)), None)
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP': kind='image/webp'
    return kind if kind and header.split(';')[0].strip().lower() == kind else None


class AvatarFetcher:
    def __init__(self, token='', *, telegram_api=None, credential_observer=None):
        self.token=token
        self.telegram_api=telegram_api or (TelegramApi(token,timeout_seconds=3,credential_observer=credential_observer) if token else None)
        self.download_slots=BoundedSemaphore(4)
        self.dns_slots=BoundedSemaphore(4)
        self.dns_pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='avatar-dns')

    def close(self):
        self.dns_pool.shutdown(wait=False,cancel_futures=True)

    def fetch(self, provider, reference):
        if not self.download_slots.acquire(blocking=False): return None
        result=None
        try:
            deadline=time.monotonic()+8
            if provider=='x':
                if not valid_x_avatar_url(reference): return None
                url=reference
            elif provider=='telegram' and self.telegram_api and self.token:
                metadata=self.telegram_api.call('getFile',file_id=reference)
                path=metadata.get('file_path') if isinstance(metadata,dict) else None
                if not isinstance(path,str) or not re.fullmatch(r'[A-Za-z0-9_/-]+\.[A-Za-z0-9]+',path) or '..' in path or path.startswith('/'):
                    return None
                if type(metadata.get('file_size')) is int and metadata['file_size']>MAX_BYTES:return None
                url='https://api.telegram.org/file/bot'+quote(self.token,safe=':')+'/'+path
            else:return None
            result=self._download(url,deadline)
        except Exception:
            result=None
        finally:
            self.download_slots.release()
        return result

    def _addresses(self,host,deadline):
        if not self.dns_slots.acquire(blocking=False): raise ValueError('avatar_dns_busy')
        # A cancelled avatar cannot occupy an executor thread indefinitely.
        try:
            future = self.dns_pool.submit(resolve_addresses, host, 443, time.monotonic() + DNS_TIMEOUT_SECONDS,
                                          resolver=socket.getaddrinfo)
        except Exception:
            self.dns_slots.release();raise
        future.add_done_callback(lambda _:self.dns_slots.release())
        try: records=future.result(timeout=_remaining(deadline))
        except TimeoutError: raise ValueError('avatar_timeout') from None
        addresses=list(dict.fromkeys(record[4][0] for record in records))
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):raise ValueError('avatar_address_invalid')
        return addresses

    def _download(self,url,deadline):
        parsed=urlsplit(url)
        addresses=self._addresses(parsed.hostname,deadline)
        connection=_PinnedConnection(parsed.hostname,addresses[0],deadline)
        guard = SocketDeadline(deadline)
        response = None
        try:
            target=parsed.path+('?' + parsed.query if parsed.query else '')
            connection.request('GET',target,headers={'Accept':'image/jpeg,image/png,image/gif,image/webp','Accept-Encoding':'identity'})
            if connection.sock is not None:
                guard.attach(connection.sock)
            response=connection.getresponse()
            if response.status!=200 or response.getheader('Content-Encoding','identity').lower()!='identity':return None
            length=response.getheader('Content-Length')
            if length is not None and (not length.isdigit() or int(length)>MAX_BYTES):return None
            body=bytearray()
            while len(body)<=MAX_BYTES:
                remaining=_remaining(deadline)
                if connection.sock:connection.sock.settimeout(remaining)
                chunk=response.read1(min(16384,MAX_BYTES+1-len(body)))
                if not chunk:break
                body.extend(chunk)
            if not body or len(body)>MAX_BYTES:return None
            mime=image_type(body,response.getheader('Content-Type',''))
            return (bytes(body),mime) if mime else None
        finally:
            guard.stop()
            if response is not None:
                response.close()
            connection.close()
