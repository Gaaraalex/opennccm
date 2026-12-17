"""Cambium cnPilot e410 simulado (SSH) para pruebas: se comporta como el equipo del reporte (firmware 3.11.4.1-r3).

- El prompt («E410-PRUEBA(config)# ») sale una sola vez, al abrir la sesión.
- Solo «\\r» es Enter. Con «\\n» responde una línea vacía y no vuelve a mostrar el prompt (Netmiko «generic» se quedaba
  esperándolo y el respaldo terminaba en «Salida de configuración vacía o inválida»).
- En las líneas en blanco de la salida mete un U+200B (espacio de ancho cero).
- «show config» da la configuración y «show interface» la tabla de puertos (eth1 arriba, columnas sin alinear con el
  encabezado, como el equipo real).

Uso: fakecnpilot.py [puerto]   (usuario admin / clave admin)
"""
import socket
import sys
import threading

import paramiko

HOST_KEY = paramiko.RSAKey.generate(2048)
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 2240
PROMPT = "E410-PRUEBA(config)# "
ZW = "​"
CONFIG = f"""# cnPilot e410 configuration
{ZW}
hostname E410-PRUEBA
{ZW}
wireless radio 1
  channel 6
  txpower 20
{ZW}
wlan 1
  ssid PRUEBA
  security wpa2-psk
  passphrase 1 cifrada
{ZW}
interface eth1
  mtu 1500
{ZW}
management-access ssh
"""
INTERFACES = """Interface  MAC                 Status  Speed  Duplex  MTU
eth1   58-C1-7A-0F-FF-D8   UP   1000M   FULL   1500
eth2   58-C1-7A-0F-FF-D9   DOWN   0M   HALF   1500
"""
COMMANDS = {"show config": CONFIG, "show interface": INTERFACES}


class Server(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username, password) == ("admin", "admin") else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, *a):
        return True

    def check_channel_shell_request(self, channel):
        return True


def out(chan, text):
    chan.send(text.replace("\r\n", "\n").replace("\n", "\r\n"))


def session(chan):
    out(chan, "\nWelcome to cnPilot e410\n" + PROMPT)
    line = ""
    while True:
        data = chan.recv(1024)
        if not data:
            return
        for ch in data.decode("utf-8", "replace"):
            if ch == "\n":  # el equipo no toma «\n» como Enter: línea vacía, sin prompt
                out(chan, "\n")
                continue
            if ch != "\r":
                line += ch
                chan.send(ch)  # eco
                continue
            cmd, line = line.strip(), ""
            out(chan, "\n")
            if cmd in ("exit", "quit", "logout"):
                chan.close()
                return
            if cmd:
                out(chan, COMMANDS.get(cmd, f"% Unknown command: {cmd}\n"))
            out(chan, PROMPT)


def handle(client):
    t = paramiko.Transport(client)
    t.add_server_key(HOST_KEY)
    t.local_version = "SSH-2.0-dropbear_2019.78"
    try:
        t.start_server(server=Server())
        chan = t.accept(30)
        if chan is not None:
            session(chan)
    except Exception:  # noqa: BLE001
        pass
    finally:
        t.close()


def main():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", PORT))
    s.listen(20)
    print(f"cnPilot simulado en 127.0.0.1:{PORT}", flush=True)
    while True:
        c, _ = s.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
