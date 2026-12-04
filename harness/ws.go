package main

import (
	"bufio"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

const wsGUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
const maxFramePayload = 16 * 1024 * 1024 // 16 MB

// WSConn is a minimal RFC 6455 WebSocket connection built strictly on Go stdlib
// so the harness compiles offline in air-gapped RHEL 8 without external modules.
type WSConn struct {
	conn net.Conn
	br   *bufio.Reader
	wmu  sync.Mutex
}

// normalizeOrigin extracts scheme://host[:port] in lowercase for strict origin matching.
func normalizeOrigin(raw string) string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return ""
	}
	u, err := url.Parse(trimmed)
	if err != nil || u.Scheme == "" || u.Host == "" {
		return strings.ToLower(strings.TrimRight(trimmed, "/"))
	}
	return strings.ToLower(u.Scheme) + "://" + strings.ToLower(u.Host)
}

// originMatches enforces strict origin validation when allowedOrigin is configured.
// Missing Origin headers are rejected whenever allowedOrigin is non-empty.
func originMatches(origin, allowedOrigin string) bool {
	allowed := normalizeOrigin(allowedOrigin)
	if allowed == "" {
		return true
	}
	actual := normalizeOrigin(origin)
	if actual == "" {
		return false
	}
	return actual == allowed
}

func headerContainsToken(headerVal, token string) bool {
	for _, part := range strings.Split(headerVal, ",") {
		if strings.EqualFold(strings.TrimSpace(part), token) {
			return true
		}
	}
	return false
}

func upgradeWebSocket(w http.ResponseWriter, r *http.Request, allowedOrigin string) (*WSConn, error) {
	if !strings.EqualFold(strings.TrimSpace(r.Header.Get("Upgrade")), "websocket") ||
		!headerContainsToken(r.Header.Get("Connection"), "upgrade") {
		http.Error(w, "websocket upgrade required", http.StatusBadRequest)
		return nil, errors.New("missing websocket upgrade headers")
	}

	origin := r.Header.Get("Origin")
	if !originMatches(origin, allowedOrigin) {
		http.Error(w, "forbidden origin", http.StatusForbidden)
		return nil, errors.New("origin rejected: " + origin)
	}

	key := strings.TrimSpace(r.Header.Get("Sec-WebSocket-Key"))
	if key == "" {
		http.Error(w, "missing Sec-WebSocket-Key", http.StatusBadRequest)
		return nil, errors.New("missing websocket key")
	}

	hj, ok := w.(http.Hijacker)
	if !ok {
		http.Error(w, "hijacking not supported", http.StatusInternalServerError)
		return nil, errors.New("hijacker unsupported")
	}

	conn, brw, err := hj.Hijack()
	if err != nil {
		return nil, err
	}
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetKeepAlive(true)
		_ = tc.SetKeepAlivePeriod(30 * time.Second)
	}

	h := sha1.Sum([]byte(key + wsGUID))
	accept := base64.StdEncoding.EncodeToString(h[:])

	resp := "HTTP/1.1 101 Switching Protocols\r\n" +
		"Upgrade: websocket\r\n" +
		"Connection: Upgrade\r\n" +
		"Sec-WebSocket-Accept: " + accept + "\r\n\r\n"

	if _, err := conn.Write([]byte(resp)); err != nil {
		_ = conn.Close()
		return nil, err
	}

	return &WSConn{conn: conn, br: brw.Reader}, nil
}

func (ws *WSConn) Close() error {
	return ws.conn.Close()
}

func (ws *WSConn) ReadText() ([]byte, error) {
	var assembled []byte
	for {
		b0, err := ws.br.ReadByte()
		if err != nil {
			return nil, err
		}
		b1, err := ws.br.ReadByte()
		if err != nil {
			return nil, err
		}

		fin := (b0 & 0x80) != 0
		opcode := b0 & 0x0F
		masked := (b1 & 0x80) != 0
		length := uint64(b1 & 0x7F)

		if !masked {
			return nil, errors.New("unmasked client websocket frame")
		}

		if length == 126 {
			var ext uint16
			if err := binary.Read(ws.br, binary.BigEndian, &ext); err != nil {
				return nil, err
			}
			length = uint64(ext)
		} else if length == 127 {
			if err := binary.Read(ws.br, binary.BigEndian, &length); err != nil {
				return nil, err
			}
		}

		if length > maxFramePayload || uint64(len(assembled))+length > maxFramePayload {
			return nil, errors.New("websocket frame too large")
		}

		var maskKey [4]byte
		if _, err := io.ReadFull(ws.br, maskKey[:]); err != nil {
			return nil, err
		}

		payload := make([]byte, length)
		if _, err := io.ReadFull(ws.br, payload); err != nil {
			return nil, err
		}
		for i := uint64(0); i < length; i++ {
			payload[i] ^= maskKey[i%4]
		}

		switch opcode {
		case 0x8: // Close
			_ = ws.writeFrame(0x8, nil)
			return nil, io.EOF
		case 0x9: // Ping -> reply Pong
			_ = ws.writeFrame(0xA, payload)
			continue
		case 0xA: // Pong
			continue
		case 0x1, 0x0: // Text or Continuation
			assembled = append(assembled, payload...)
			if fin {
				return assembled, nil
			}
		default:
			continue
		}
	}
}

func (ws *WSConn) WriteText(payload []byte) error {
	return ws.writeFrame(0x1, payload)
}

func (ws *WSConn) writeFrame(opcode byte, payload []byte) error {
	ws.wmu.Lock()
	defer ws.wmu.Unlock()

	header := make([]byte, 0, 10)
	header = append(header, 0x80|opcode)
	n := len(payload)
	switch {
	case n < 126:
		header = append(header, byte(n))
	case n <= 65535:
		header = append(header, 126, byte(n>>8), byte(n))
	default:
		header = append(header, 127)
		var buf [8]byte
		binary.BigEndian.PutUint64(buf[:], uint64(n))
		header = append(header, buf[:]...)
	}

	if _, err := ws.conn.Write(header); err != nil {
		return err
	}
	if n > 0 {
		if _, err := ws.conn.Write(payload); err != nil {
			return err
		}
	}
	return nil
}
