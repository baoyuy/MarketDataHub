package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestStreamURLs(t *testing.T) {
	symbols := make([]string, 32)
	for index := range symbols {
		symbols[index] = fmt.Sprintf("%s%02dUSDT", strings.Repeat("A", 30), index)
	}
	groups := []struct {
		base    string
		streams []string
	}{
		{"wss://fstream.binance.com/public/stream", []string{"bookTicker", "depth20@500ms"}},
		{"wss://fstream.binance.com/market/stream", []string{"ticker", "markPrice@1s", "kline_1m", "aggTrade", "forceOrder"}},
		{"wss://stream.binance.com:443/stream", []string{"bookTicker", "depth20@1000ms", "ticker", "kline_1m", "aggTrade"}},
		{"wss://fstream.binance.com/market/stream", []string{"kline_5m", "kline_15m", "kline_30m", "kline_1h", "kline_2h",
			"kline_4h", "kline_6h", "kline_12h", "kline_1d", "kline_1w"}},
	}
	want := make(map[string]int)
	for index, group := range groups {
		for _, symbol := range symbols {
			for _, stream := range group.streams {
				want[group.base+"?streams="+strings.ToLower(symbol)+"@"+stream] = index
			}
		}
	}
	for _, endpoint := range streamURLs(symbols) {
		if len(endpoint) > 4096 {
			t.Fatalf("oversized URL: %d bytes", len(endpoint))
		}
		base, names, _ := strings.Cut(endpoint, "?streams=")
		group := -1
		for _, name := range strings.Split(names, "/") {
			key := base + "?streams=" + name
			index, ok := want[key]
			if !ok {
				t.Fatalf("unexpected or duplicate stream: %s", key)
			}
			if group != -1 && index != group {
				t.Fatalf("mixed connection groups %d and %d", group, index)
			}
			group = index
			delete(want, key)
		}
	}
	if len(want) != 0 {
		t.Fatalf("missing %d streams", len(want))
	}
}

func localSocket(t *testing.T, handle func(*websocket.Conn)) string {
	t.Helper()
	upgrader := websocket.Upgrader{}
	server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		connection, err := upgrader.Upgrade(writer, request, nil)
		if err != nil {
			t.Errorf("upgrade: %v", err)
			return
		}
		defer connection.Close()
		handle(connection)
	}))
	t.Cleanup(server.Close)
	return "ws" + strings.TrimPrefix(server.URL, "http")
}

func TestFeedKindsAndCancellation(t *testing.T) {
	for _, example := range []struct {
		stream string
		spot   bool
		kind   string
	}{
		{"btcusdt@kline_1w", false, "kline_1w"},
		{"btcusdt@markPrice@1s", false, "markPrice"},
		{"btcusdt@kline_1m", true, "spot_kline_1m"},
		{"btcusdt@depth20@1000ms", true, "spot_depth20"},
	} {
		t.Run(example.kind, func(t *testing.T) {
			data := json.RawMessage(`{"E":123,"s":"BTCUSDT"}`)
			endpoint := localSocket(t, func(connection *websocket.Conn) {
				connection.WriteJSON(envelope{example.stream, data})
				connection.ReadMessage()
			})
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			updates := make(chan event)
			done := make(chan error, 1)
			go func() { done <- feed(ctx, endpoint, example.spot, time.Minute, updates) }()
			select {
			case update := <-updates:
				if update.Symbol != "BTCUSDT" || update.Kind != example.kind || string(update.Data) != string(data) {
					t.Fatalf("unexpected update: %+v", update)
				}
			case err := <-done:
				t.Fatal(err)
			case <-time.After(3 * time.Second):
				t.Fatal("missing update")
			}
			cancel()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("cancellation did not interrupt read")
			}
		})
	}
}

func TestReconnect(t *testing.T) {
	for _, cause := range []string{"idle", "disconnect"} {
		t.Run(cause, func(t *testing.T) {
			t.Parallel()
			var attempts atomic.Int32
			endpoint := localSocket(t, func(connection *websocket.Conn) {
				if attempts.Add(1) == 1 {
					if cause == "idle" {
						connection.ReadMessage()
					}
					return
				}
				connection.WriteJSON(envelope{"btcusdt@kline_5m", json.RawMessage(`{"E":123}`)})
				connection.ReadMessage()
			})
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			updates := make(chan event)
			done := make(chan struct{})
			go func() {
				defer close(done)
				reconnect(ctx, endpoint, 200*time.Millisecond, updates)
			}()
			select {
			case update := <-updates:
				if update.Kind != "kline_5m" || attempts.Load() != 2 {
					t.Fatalf("unexpected update after %d attempts: %+v", attempts.Load(), update)
				}
			case <-time.After(5 * time.Second):
				t.Fatal("missing update after reconnect")
			}
			cancel()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("reconnect loop did not stop")
			}
		})
	}
}
