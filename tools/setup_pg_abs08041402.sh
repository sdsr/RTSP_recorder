#!/usr/bin/env bash
cd ~/RTSP_recorder && python3 - <<'CAMERA_SETUP_PY'
import getpass
import errno
import hashlib
import http.client
import socket
import ssl
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlencode, urlsplit

import record as r

MODEL = 'PG-ABS08041402'
TARGETS = [('10.10.50.61', '북'), ('10.10.50.62', '동'), ('10.10.50.63', '남'), ('10.10.50.64', '서')]


def ask(text):
    with open('/dev/tty', encoding='utf-8') as terminal:
        print(text, end=' ', flush=True)
        answer = terminal.readline()
        if not answer:
            raise SystemExit('터미널 입력이 종료되었습니다.')
        return answer.strip()


def connection_lost(error):
    # record.py wraps HTTPS transport failures, and can wrap them again to
    # report the backup path after a write. Keep auth/model/backup errors fatal.
    offline = {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN,
               errno.ETIMEDOUT, errno.EPIPE, errno.ECONNRESET,
               errno.ECONNABORTED, errno.ECONNREFUSED}
    if hasattr(errno, 'EHOSTDOWN'):
        offline.add(errno.EHOSTDOWN)
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (TimeoutError, socket.timeout, ConnectionError, ssl.SSLEOFError,
                              http.client.IncompleteRead)):
            return True
        if isinstance(error, OSError) and error.errno in offline:
            return True
        error = error.__cause__ or error.__context__
    return False


class Lens:
    # Read the *device's* advertised channel-0 commands before choosing a lens operation.
    def __init__(self, client):
        self.client = client
        self.schema = r._camera_xml(client.get('/stw-cgi/attributes.cgi/cgis'))
        self.attributes = r._camera_xml(client.get('/stw-cgi/attributes.cgi/attributes'))

    def param(self, cgi, menu, action, key):
        return self.schema.find("cgi[@name='%s']/submenu[@name='%s']/action[@name='%s']/parameter[@name='%s'][@request='true']" % (cgi, menu, action, key))

    def options(self, cgi, menu, action, key):
        param = self.param(cgi, menu, action, key)
        return [] if param is None else [n.get('value') for n in param.findall('dataType/enum/entry')]

    def request(self, cgi, menu, action, **args):
        client = self.client
        params = dict(msubmenu=menu, action=action, Channel='0', **args)
        uri = '/stw-cgi/' + cgi + '.cgi?' + urlencode(params)
        connection = http.client.HTTPSConnection(client.host, 443, timeout=8, context=client.context)
        try:
            connection.connect()
            if hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest() != client.certificate:
                raise ValueError('조회 이후 카메라 인증서가 달라졌습니다.')
            if not client.challenge:
                raise ValueError('카메라의 Digest 인증 정보를 확인할 수 없습니다.')
            client.nonce_count += 1
            auth = r._camera_digest_header(client.challenge, client.username, client.password, uri, client.nonce_count)
            connection.request('GET', uri, headers={'Authorization': auth, 'Accept':'text/plain', 'Connection':'close'})
            res = connection.getresponse()
            raw = res.read(65537)
            if res.status != 200 or len(raw) > 65536:
                raise ValueError('렌즈 요청 결과를 확인하지 못했습니다 (HTTP %s).' % res.status)
            text = raw.decode('utf-8-sig').strip()
            if action == 'control' and text.lower() not in ('ok', 'success'):
                raise ValueError('렌즈 제어 응답을 확인하지 못했습니다. 카메라 화면을 확인하세요.')
            return text
        finally:
            connection.close()

    def optical_limit(self):
        # General PTZ limits can include digital zoom. Accept only an explicitly
        # optical ratio reported by this camera, within its absolute Zoom range.
        param = self.param('ptzcontrol', 'absolute', 'control', 'Zoom')
        if param is None or 'Zoom' not in self.options('ptzcontrol', 'query', 'view', 'Query'):
            return None
        limits = set()
        for node in self.attributes.iter('attribute'):
            if node.get('name') in ('MaxOpticalZoomRatio', 'OpticalZoomRatio', 'MaxOpticalZoom'):
                try:
                    value = Decimal(node.get('value', '').lower().rstrip('x'))
                    if value.is_finite() and value > 1:
                        limits.add(value)
                except InvalidOperation:
                    pass
        if len(limits) != 1:
            return None
        limit = limits.pop()
        for kind in ('int', 'float', 'double'):
            bounds = param.find('dataType/' + kind)
            if bounds is not None:
                try:
                    if Decimal(bounds.get('min', '')) == 1 and limit <= Decimal(bounds.get('max', '')):
                        return limit
                except InvalidOperation:
                    pass
        return None

    def zoom_then_focus(self):
        limit = self.optical_limit()
        if limit is None:
            zoom_status = '최대 광학 줌 수동 확인 필요 (현재 화각 유지)'
        else:
            self.request('ptzcontrol', 'absolute', 'control', Zoom=format(limit, 'f'))
            for _ in range(15):
                time.sleep(1)
                rows = r._camera_pairs(self.request('ptzcontrol','query','view',Query='Zoom'))
                try:
                    actual = Decimal(rows.get('Channel.0.Zoom', rows.get('Zoom', '')))
                    if actual.is_finite() and abs(actual - limit) <= Decimal('0.01'):
                        break
                except InvalidOperation:
                    pass
            else:
                raise ValueError('최대 줌 도달을 확인하지 못했습니다. 구도와 초점을 웹 화면에서 확인하세요.')
            print('광학 줌 확인:', limit, '배')
            zoom_status = '최대 줌 %s배 확인' % limit
        for key in ('Mode', 'Model'):
            if 'SimpleFocus' in self.options('image','focus','control',key):
                self.request('image','focus','control',**{key:'SimpleFocus'})
                return zoom_status + ' / 현재 화각에서 자동 초점 요청 수락'
        return zoom_status + ' / 자동 초점 수동 확인 필요'


def set_recorder_4k(ctl, ip):
    # Identify the saved row by IP in the same config revision used by the writer.
    data, revision = ctl.read_config()
    rows = data.get('cameras')
    if not isinstance(rows, list):
        return '녹화 경로: setup.ini에서 확인 필요'
    matches = [row for row in rows if isinstance(row, dict) and
               'url' in row and urlsplit(row['url']).hostname == ip]
    if len(matches) != 1:
        return '녹화 경로: 직접 등록한 IP가 한 건이어야 함 (현재 %d건)' % len(matches)
    row = matches[0]
    if not r._direct_camera_details(row):
        return '녹화 경로: 기존 개별 설정 확인 필요'
    if urlsplit(row['url']).path == '/profile4/media.smp':
        return '녹화 경로: 이미 4번'
    ctl.use_recording_profile(row['name'], '4', revision)
    return '녹화 경로: 4번 저장 완료'


def main():
    cfg = Path('recording.json').resolve()
    if not cfg.is_file():
        raise SystemExit('~/RTSP_recorder에서 bash run.sh로 초기 설정 파일을 생성한 뒤 실행하세요.')
    ctl = r.RecorderUiController(cfg)
    def check_idle():
        state = ctl.state()
        if state.get('error') or state.get('running') or state.get('external_running') or state.get('active_cameras'):
            raise ValueError('녹화·예약 대기를 중지하고 녹화기 설정 상태를 확인하세요.')
    completed = []
    offline = []
    incomplete = []
    try:
        check_idle()
        password = getpass.getpass('카메라 4대의 공통 admin 비밀번호: ')
        if not password:
            raise SystemExit('비밀번호가 비어 있습니다.')
        cameras = [r.Camera('field_'+ip.rsplit('.',1)[1], 'rtsp://admin:'+quote(password,safe='')+'@'+ip+'/profile4/media.smp') for ip,_ in TARGETS]
        scope = SimpleNamespace(config_path=cfg, action_lock=ctl.action_lock, closing=False,
                                read_config=ctl.read_config, state=ctl.state, settings=lambda:SimpleNamespace(cameras=cameras))
        manager = r.CameraProfileManager(scope)
        print('대상: ' + ', '.join(ip + ' ' + direction for ip, direction in TARGETS))
        print('PG-ABS08041402 · H.264 2번 720p/15fps, 4번 4K/30fps, 기본 4번 · 최대 광학 줌 및 자동 초점')
        choice = ask('1 = 카메라만 적용, 2 = 녹화기에 직접 등록된 대상의 녹화 주소도 4번으로 변경, 그 외 = 종료:')
        if choice not in ('1', '2'):
            return
        for (ip,direction), camera in zip(TARGETS,cameras):
            print('\n[%s / %s] https://%s' % (direction, ip, ip), flush=True)
            check_idle()
            try:
                plan = manager.plan(camera.name, default_profile4=True)
            except (r.CameraProfileError, OSError, http.client.HTTPException) as exc:
                if not connection_lost(exc):
                    raise
                offline.append(ip)
                print(f'{ip} 연결 실패 · 건너뜀', flush=True)
                continue
            entry = manager.plans[plan['token']]
            identity = entry['snapshot']['identity']
            model = identity.get('Model') or plan['model']
            if model != MODEL:
                raise ValueError('모델 불일치: '+str(model))
            print(model, '· 장비', identity.get('SerialNumber') or identity.get('ConnectedMACAddress'))
            print('2번 HD 720p/15fps · 4번 4K/30fps · H.264 · 기본 4번')
            try:
                result = manager.apply(plan['token'])
            except (r.CameraProfileError, OSError, http.client.HTTPException) as exc:
                if not connection_lost(exc):
                    raise
                incomplete.append(ip)
                print(f'{ip} 프로필 적용 중 연결 끊김 · 변경 결과 확인 필요: {exc}', flush=True)
                continue
            completed.append(ip)
            print('프로필 재조회 확인. 백업:',result['backup'])
            check_idle()
            if choice == '2':
                try:
                    print(set_recorder_4k(ctl, ip))
                except (ValueError, OSError, http.client.HTTPException) as exc:
                    print('녹화 경로 변경 확인 필요:', exc)
                    if connection_lost(exc):
                        incomplete.append(ip)
                        continue
            try:
                print(ip, Lens(entry['client']).zoom_then_focus())
            except (ValueError, OSError, http.client.HTTPException) as exc:
                print(ip, '렌즈 결과 확인 필요:', exc)
                if connection_lost(exc):
                    incomplete.append(ip)
        if not completed or incomplete:
            raise SystemExit(1)
    except (OSError,ValueError,http.client.HTTPException) as exc:
        raise SystemExit('중단: %s' % exc)
    finally:
        if completed or offline or incomplete:
            print('\n프로필 적용 확인:', ', '.join(completed) or '없음')
            print('연결 실패로 건너뜀:', ', '.join(offline) or '없음')
            print('작업 중 연결 끊김 · 확인 필요:', ', '.join(incomplete) or '없음')
        ctl.close()

main()
CAMERA_SETUP_PY
