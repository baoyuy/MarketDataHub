package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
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
			client := &socket{spot: example.spot, idle: time.Minute, updates: updates, current: subscription{endpoint, nil}}
			go func() { done <- client.feed(ctx) }()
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
				client := &socket{idle: 200 * time.Millisecond, updates: updates, current: subscription{endpoint, nil}}
				client.reconnect(ctx)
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

func TestStableShards(t *testing.T) {
	var layout slots
	var symbols []string
	for i := range 32 {
		symbols = append(symbols, fmt.Sprintf("%s%02dUSDT", strings.Repeat("Z", 30), i))
	}
	groups := layout.reconcile(symbols)
	if len(groups) != 4 {
		t.Fatal(groups)
	}
	for _, shard := range groups {
		if len(streamURLs(shard)) != 4 {
			t.Fatal("oversized shard")
		}
	}
	if len(layout.reconcile(symbols[1:])[0]) != 7 || layout[8] != symbols[8] {
		t.Fatal("moved unrelated symbol")
	}
	layout.reconcile(append(symbols[1:], "CLOUSDT"))
	if layout[0] != "CLOUSDT" || layout[8] != symbols[8] {
		t.Fatal(layout)
	}
}

func TestWatchInput(t *testing.T) {
	changes := make(chan []string, 4)
	watch(t.Context(), strings.NewReader("null\n[\"BTC\"]\n[\"BTCUSDT\",\"BTCUSDT\"]\n[\"BTCUSDT\"]\n[]\n"), changes)
	if len(changes) != 2 || (<-changes)[0] != "BTCUSDT" || len(<-changes) != 0 {
		t.Fatal("unexpected changes")
	}
}

func TestIdleHeartbeatAndFinalDrain(t *testing.T) {
	reader, writer := io.Pipe()
	defer reader.Close()
	updates := make(chan event, 3000)
	go func() { writer.CloseWithError(writeBatches(updates, json.NewEncoder(writer), 10*time.Millisecond)) }()
	input := json.NewDecoder(reader)
	var batch []event
	if input.Decode(&batch) != nil || batch == nil || len(batch) != 0 {
		t.Fatal("missing idle wake-up")
	}
	for i := range 3000 {
		updates <- event{Kind: "ticker", Data: json.RawMessage(fmt.Sprint(i))}
	}
	close(updates)
	count := 0
	for {
		err := input.Decode(&batch)
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		for _, item := range batch {
			if !bytes.Equal(item.Data, []byte(fmt.Sprint(count))) {
				t.Fatalf("out of order at %d", count)
			}
			count++
		}
	}
	if count != 3000 {
		t.Fatal(count)
	}
}

func TestLiveSubscriptionEdits(t *testing.T) {
	var attempts atomic.Int32
	requests := make(chan string, 2)
	endpoint := localSocket(t, func(conn *websocket.Conn) {
		attempts.Add(1)
		for {
			var command struct {
				Method string
				Params []string
				ID     int
			}
			if err := conn.ReadJSON(&command); err != nil {
				return
			}
			requests <- command.Method + ":" + strings.Join(command.Params, ",")
			conn.WriteJSON(map[string]any{"id": command.ID, "result": nil})
		}
	})
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	updates := make(chan event, 8)
	changes := make(chan subscription, 1)
	btc := subscription{endpoint + "?streams=btcusdt@ticker", []string{"BTCUSDT"}}
	both := subscription{btc.endpoint + "/ethusdt@ticker", []string{"BTCUSDT", "ETHUSDT"}}
	client := &socket{"futures:market", false, time.Minute, updates, changes, btc}
	done := make(chan error, 1)
	go func() { done <- client.feed(ctx) }()
	for i, want := range []string{"", "SUBSCRIBE:ethusdt@ticker", "UNSUBSCRIBE:ethusdt@ticker"} {
		if i > 0 {
			changes <- []subscription{btc, both, btc}[i]
		}
		select {
		case link := <-updates:
			if link.Kind != "_link" || !strings.Contains(string(link.Data), `"up":true`) {
				t.Fatal(link)
			}
		case err := <-done:
			t.Fatal(err)
		case <-ctx.Done():
			t.Fatal("subscription timeout")
		}
		if i > 0 {
			if got := <-requests; got != want {
				t.Fatal(got)
			}
		}
	}
	cancel()
	<-done
	if attempts.Load() != 1 {
		t.Fatal("changed subscriptions by reconnecting")
	}
}

func TestRejectedEditReconnectsWithDesiredList(t *testing.T) {
	var attempts atomic.Int32
	endpoint := localSocket(t, func(conn *websocket.Conn) {
		if attempts.Add(1) == 1 {
			if _, _, err := conn.ReadMessage(); err == nil {
				conn.WriteJSON(map[string]any{"id": 1, "code": 2, "msg": "subscription failed"})
			}
		}
		conn.ReadMessage()
	})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	updates := make(chan event, 8)
	changes := make(chan subscription, 1)
	btc := subscription{endpoint + "?streams=btcusdt@ticker", []string{"BTCUSDT"}}
	both := subscription{btc.endpoint + "/ethusdt@ticker", []string{"BTCUSDT", "ETHUSDT"}}
	client := &socket{"futures:market", false, time.Minute, updates, changes, btc}
	done := make(chan struct{})
	go func() { defer close(done); client.reconnect(ctx) }()
	changes <- both
	for i, up := range []bool{true, false, true} {
		select {
		case link := <-updates:
			var data struct {
				Up      bool
				Symbols []string
			}
			if err := json.Unmarshal(link.Data, &data); err != nil || link.Kind != "_link" || data.Up != up || (i > 0 && len(data.Symbols) != 2) {
				t.Fatalf("unexpected link state after rejection: %s", link.Data)
			}
		case <-ctx.Done():
			t.Fatal("no reconnect after control rejection")
		}
	}
	cancel()
	<-done
	if attempts.Load() != 2 || client.current.endpoint != both.endpoint {
		t.Fatal("reconnect did not retain the new subscription")
	}
}

// Hold each end of a local socket open until the test decides which messages
// the exchange sends. No exchange credentials, internet or long timer needed.
type rotationTest struct {
	t       *testing.T
	peers   chan *websocket.Conn
	updates chan event
	changes chan subscription
	both    subscription
	stop    context.CancelFunc
}

func rotating(t *testing.T, delay time.Duration) *rotationTest {
	t.Helper()
	ctx, cancel := context.WithCancel(t.Context())
	r := &rotationTest{t, make(chan *websocket.Conn, 3), make(chan event, 16), make(chan subscription, 1), subscription{}, cancel}
	release := make(chan struct{})
	endpoint := localSocket(t, func(conn *websocket.Conn) {
		select {
		case r.peers <- conn:
		case <-release:
		}
		<-release
	})
	btc := subscription{endpoint + "?streams=btcusdt@ticker", []string{"BTCUSDT"}}
	r.both = subscription{btc.endpoint + "/ethusdt@ticker", []string{"BTCUSDT", "ETHUSDT"}}
	client := &socket{"spot:market", true, time.Minute, r.updates, r.changes, btc}
	done := make(chan error, 1)
	go func() { done <- client.feedFor(ctx, delay) }()
	t.Cleanup(func() {
		cancel()
		defer close(release)
		select {
		case err := <-done:
			if err != context.Canceled {
				t.Errorf("unexpected feed termination: %v", err)
			}
		case <-time.After(2 * time.Second):
			t.Error("feed didn't drain on cancellation")
		}
	})
	r.link(true)
	return r
}

func (r *rotationTest) peer() *websocket.Conn {
	r.t.Helper()
	select {
	case conn := <-r.peers:
		conn.SetReadDeadline(time.Now().Add(3 * time.Second))
		return conn
	case <-time.After(3 * time.Second):
		r.t.Fatal("missing socket")
		return nil
	}
}

func (r *rotationTest) next() event {
	r.t.Helper()
	select {
	case e := <-r.updates:
		return e
	case <-time.After(3 * time.Second):
		r.t.Fatal("missing event")
		return event{}
	}
}

func (r *rotationTest) link(up bool) {
	r.t.Helper()
	e := r.next()
	if e.Kind != "_link" || !strings.Contains(string(e.Data), fmt.Sprintf(`"up":%t`, up)) {
		r.t.Fatalf("want link %t, got %s: %s", up, e.Kind, e.Data)
	}
}

func (r *rotationTest) acknowledge(conn *websocket.Conn) {
	r.t.Helper()
	var command struct {
		ID     int
		Method string
		Params []string
	}
	if err := conn.ReadJSON(&command); err != nil || command.Method != "SUBSCRIBE" || strings.Join(command.Params, ",") != "ethusdt@ticker" {
		r.t.Fatalf("missing subscription: %v %+v", err, command)
	}
	conn.WriteJSON(map[string]any{"id": command.ID, "result": nil})
	r.link(true)
}

func TestShutdownRotationWhileEditing(t *testing.T) {
	r := rotating(t, time.Hour)
	old := r.peer()
	old.WriteJSON(envelope{"!serverShutdown", json.RawMessage(`{"e":"serverShutdown"}`)})
	replacement := r.peer()
	// The handshake has succeeded but the standby has not delivered a quote.
	quote := envelope{"btcusdt@ticker", json.RawMessage(`{"E":123,"c":"1.23"}`)}
	old.WriteJSON(quote)
	if e := r.next(); e.Kind != "spot_ticker" || !bytes.Equal(e.Data, quote.Data) {
		t.Fatalf("old connection not delivering during probe: %+v", e)
	}
	r.changes <- r.both
	replacement.WriteJSON(quote)
	replacement.WriteJSON(envelope{"btcusdt@ticker", json.RawMessage(`{"E":123,"c":"1.24"}`)})
	r.link(true)
	if e := r.next(); e.Kind != "spot_ticker" || !strings.Contains(string(e.Data), "1.24") {
		t.Fatalf("duplicate or missing overlapping update: %s", e.Data)
	}
	r.acknowledge(replacement)
	replacement.WriteJSON(quote)
	if e := r.next(); !bytes.Equal(e.Data, quote.Data) {
		t.Fatal("repeated same-connection packet incorrectly suppressed")
	}
}

func TestStandbyRequiresSubscribedStream(t *testing.T) {
	sub := subscription{spotMarket + "btcusdt@depth20@1000ms", []string{"BTCUSDT"}}
	if !sub.expects(event{Symbol: "BTCUSDT", Kind: "spot_depth20"}) ||
		sub.expects(event{Symbol: "ETHUSDT", Kind: "spot_depth20"}) ||
		sub.expects(event{Symbol: "BTCUSDT", Kind: "spot_depth"}) {
		t.Fatal("replacement accepted an unrelated symbol/stream or rejected a default rate")
	}
}

func TestScheduledRotationRetriesWithoutDroppingLiveFeed(t *testing.T) {
	for range 100 {
		if d := lifetime(); d < 23*time.Hour || d >= 23*time.Hour+30*time.Minute {
			t.Fatalf("unsafe rotation delay: %v", d)
		}
	}
	r := rotating(t, 20*time.Millisecond)
	old, failed := r.peer(), r.peer()
	failed.WriteJSON(map[string]any{"code": 1, "msg": "unavailable"})
	r.changes <- r.both
	r.acknowledge(old)
	old.WriteJSON(envelope{"!serverShutdown", json.RawMessage(`{}`)})
	next := r.peer()
	next.WriteJSON(envelope{"ethusdt@ticker", json.RawMessage(`{"E":125}`)})
	r.link(true)
	if e := r.next(); e.Symbol != "ETHUSDT" || e.Kind != "spot_ticker" {
		t.Fatalf("failed to retain desired watchlist or first quote: %+v", e)
	}
}

func TestInterruptedRotationMarksDowntime(t *testing.T) {
	r := rotating(t, 20*time.Millisecond)
	old, next := r.peer(), r.peer()
	old.Close()
	r.link(false)
	next.WriteJSON(envelope{"btcusdt@ticker", json.RawMessage(`{"E":123}`)})
	r.link(true)
	if e := r.next(); e.Kind != "spot_ticker" {
		t.Fatal(e)
	}
}

func TestCancelDuringRotation(t *testing.T) {
	r := rotating(t, 20*time.Millisecond)
	old, next := r.peer(), r.peer()
	r.stop()
	for _, conn := range []*websocket.Conn{old, next} {
		_, _, err := conn.ReadMessage()
		if deadline, ok := err.(interface{ Timeout() bool }); err == nil || (ok && deadline.Timeout()) {
			t.Fatalf("socket not closed on cancellation: %v", err)
		}
	}
}
