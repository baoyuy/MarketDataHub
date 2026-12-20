package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"math/rand/v2"
	"os"
	"os/signal"
	"regexp"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/gorilla/websocket"
)

const (
	futuresPublic = "wss://fstream.binance.com/public/stream?streams="
	futuresMarket = "wss://fstream.binance.com/market/stream?streams="
	spotMarket    = "wss://stream.binance.com:443/stream?streams="
	maxURLBytes   = 4096
)

type envelope struct {
	Stream string          `json:"stream"`
	Data   json.RawMessage `json:"data"`
}

type event struct {
	Symbol   string          `json:"symbol"`
	Kind     string          `json:"kind"`
	Data     json.RawMessage `json:"data"`
	Received int64           `json:"received,omitempty"`
}

func streamURLs(symbols []string) []string {
	var endpoints []string
	add := func(base string, streams ...string) {
		var endpoint strings.Builder
		for _, symbol := range symbols {
			prefix := strings.ToLower(symbol) + "@"
			names := prefix + strings.Join(streams, "/"+prefix)
			if endpoint.Len()+1+len(names) > maxURLBytes {
				endpoints = append(endpoints, endpoint.String())
				endpoint.Reset()
			}
			if endpoint.Len() == 0 {
				endpoint.WriteString(base)
			} else {
				endpoint.WriteByte('/')
			}
			endpoint.WriteString(names)
		}
		if endpoint.Len() > 0 {
			endpoints = append(endpoints, endpoint.String())
		}
	}
	add(futuresPublic, "bookTicker", "depth20@500ms")
	add(futuresMarket, "ticker", "markPrice@1s", "kline_1m", "aggTrade", "forceOrder")
	add(spotMarket, "bookTicker", "depth20@1000ms", "ticker", "kline_1m", "aggTrade")
	add(futuresMarket, "kline_5m", "kline_15m", "kline_30m", "kline_1h", "kline_2h",
		"kline_4h", "kline_6h", "kline_12h", "kline_1d", "kline_1w")
	return endpoints
}

var validSymbol = regexp.MustCompile(`^[A-Z0-9]{1,32}USDT$`)

func validList(symbols []string) bool {
	if len(symbols) > 32 {
		return false
	}
	seen := make(map[string]bool, len(symbols))
	for _, s := range symbols {
		if !validSymbol.MatchString(s) || seen[s] {
			return false
		}
		seen[s] = true
	}
	return true
}

// Eight longest valid symbol names fit even the ten-interval URL. Keep each
// existing symbol in its original slot: removing one must not reshuffle peers.
type slots [32]string

func (s *slots) reconcile(symbols []string) map[int][]string {
	for i, symbol := range s {
		if !slices.Contains(symbols, symbol) {
			s[i] = ""
		}
	}
	for _, symbol := range symbols {
		if !slices.Contains(s[:], symbol) {
			s[slices.Index(s[:], "")] = symbol
		}
	}
	groups := make(map[int][]string)
	for i, symbol := range s {
		if symbol != "" {
			groups[i/8] = append(groups[i/8], symbol)
		}
	}
	return groups
}

type subscription struct {
	endpoint string
	symbols  []string
}

func (sub subscription) expects(e event) bool {
	if !slices.Contains(sub.symbols, e.Symbol) {
		return false
	}
	_, streams, _ := strings.Cut(sub.endpoint, "?streams=")
	name := strings.ToLower(e.Symbol) + "@" + strings.TrimPrefix(e.Kind, "spot_")
	for _, stream := range strings.Split(streams, "/") {
		// The exchange may omit the default rate suffix in the envelope.
		if stream == name || strings.HasPrefix(stream, name+"@") {
			return true
		}
	}
	return false
}

type socket struct {
	channel string
	spot    bool
	idle    time.Duration
	updates chan<- event
	changes chan subscription
	current subscription
}

func (s *socket) state(up bool) {
	if s.channel == "" {
		return
	}
	data, _ := json.Marshal(map[string]any{"channel": s.channel, "symbols": s.current.symbols, "up": up, "time": time.Now().UnixMilli()})
	s.updates <- event{Kind: "_link", Data: data}
}

type message struct {
	envelope
	ID     int             `json:"id"`
	Result json.RawMessage `json:"result"`
	Code   *int            `json:"code"`
}

func (m message) market(spot bool) event {
	parts := strings.Split(m.Stream, "@")
	if len(parts) < 2 {
		return event{}
	}
	kind := parts[1]
	if spot {
		kind = "spot_" + kind
	}
	return event{strings.ToUpper(parts[0]), kind, m.Data, time.Now().UnixMilli()}
}

// A connection owns its reply and shutdown channels: an old subscription
// acknowledgement or maintenance notice must never affect its successor.
type liveFeed struct {
	*websocket.Conn
	cancel   context.CancelFunc
	replies  chan int
	shutdown chan struct{}
	finished chan error
	recent   [512]event
}

func (f *liveFeed) close() {
	f.cancel()
	f.Close()
	<-f.finished
}

func (s *socket) start(ctx context.Context, conn *websocket.Conn, first event, previous *liveFeed) *liveFeed {
	reader, cancel := context.WithCancel(ctx)
	f := &liveFeed{Conn: conn, cancel: cancel, replies: make(chan int, 2), shutdown: make(chan struct{}, 1), finished: make(chan error, 1)}
	go func() {
		f.finished <- s.read(reader, f, first, previous)
		close(f.finished)
	}()
	return f
}

func (s *socket) read(ctx context.Context, f *liveFeed, first event, previous *liveFeed) error {
	// Match only byte-identical cross-socket packets at the boundary, once
	// each. Never collapse repeated records on the same connection, or infer
	// equality from the time alone. Oversized or uncertain cases pass through.
	type key struct{ symbol, kind, data string }
	var overlap map[key][]int64
	if previous != nil {
		overlap = make(map[key][]int64)
		for _, e := range &previous.recent {
			if e.Received >= first.Received-500 && e.Received <= first.Received+500 {
				k := key{e.Symbol, e.Kind, string(e.Data)}
				overlap[k] = append(overlap[k], e.Received)
			}
		}
	}
	index := 0
	forward := func(e event) {
		if overlap != nil {
			if e.Received > first.Received+500 {
				overlap = nil
			} else {
				k := key{e.Symbol, e.Kind, string(e.Data)}
				for i, stamp := range overlap[k] {
					if delta := stamp - e.Received; delta >= -500 && delta <= 500 {
						overlap[k] = slices.Delete(overlap[k], i, i+1)
						return
					}
				}
			}
		}
		if len(e.Data) <= 4096 {
			f.recent[index%len(f.recent)] = e
			index++
		}
		// The batcher outlives all readers; drain even on shutdown.
		s.updates <- e
	}
	if first.Kind != "" {
		forward(first)
	}
	for {
		if err := f.SetReadDeadline(time.Now().Add(s.idle)); err != nil {
			return err
		}
		var m message
		if err := f.ReadJSON(&m); err != nil {
			return err
		}
		switch {
		case m.Code != nil:
			return errors.New("stream control rejected")
		case m.ID != 0:
			if string(m.Result) != "null" {
				return errors.New("invalid stream acknowledgement")
			}
			select {
			case f.replies <- m.ID:
			case <-ctx.Done():
				return ctx.Err()
			}
		case m.Stream == "!serverShutdown":
			select {
			case f.shutdown <- struct{}{}:
			default:
			}
		default:
			if e := m.market(s.spot); e.Kind != "" {
				forward(e)
			}
		}
	}
}

func streamDifference(a, b string) []string {
	_, left, _ := strings.Cut(a, "?streams=")
	_, right, _ := strings.Cut(b, "?streams=")
	wanted := strings.Split(right, "/")
	var names []string
	for _, name := range strings.Split(left, "/") {
		if !slices.Contains(wanted, name) {
			names = append(names, name)
		}
	}
	return names
}

func dial(ctx context.Context, endpoint string) (*websocket.Conn, error) {
	connection, response, err := websocket.DefaultDialer.DialContext(ctx, endpoint, nil)
	if err != nil {
		if response != nil {
			response.Body.Close()
		}
		return nil, err
	}
	connection.SetReadLimit(2 << 20)
	return connection, nil
}

type replacement struct {
	conn  *websocket.Conn
	first event
	err   error
}

// A completed HTTP handshake alone doesn't prove the new stream works.
// The old reader stays authoritative until this probe returns a market event.
func prepare(ctx context.Context, sub subscription, spot bool) <-chan replacement {
	ready := make(chan replacement)
	go func() {
		probe, cancel := context.WithTimeout(ctx, 6*time.Second)
		defer cancel()
		conn, err := dial(probe, sub.endpoint)
		var first event
		if err == nil {
			interrupt := context.AfterFunc(probe, func() { conn.Close() })
			var m message
			err = conn.ReadJSON(&m)
			if !interrupt() {
				err = probe.Err()
			}
			first = m.market(spot)
			if err == nil && (m.Code != nil || m.ID != 0 || len(first.Data) <= 2 ||
				first.Data[0] != '{' || !sub.expects(first)) {
				err = errors.New("invalid replacement stream")
			}
		}
		// Transfer ownership only if the controller still wants this connection.
		select {
		case ready <- replacement{conn, first, err}:
			if err == nil {
				return
			}
		case <-ctx.Done():
		}
		if conn != nil {
			conn.Close()
		}
	}()
	return ready
}

// Jitter per connection, with at least half an hour for failed probes before
// the exchange's 24 hour disconnect. Timers use the monotonic clock.
func lifetime() time.Duration { return 23*time.Hour + rand.N(30*time.Minute) }

func (s *socket) feed(ctx context.Context) error {
	return s.feedFor(ctx, lifetime())
}

func (s *socket) feedFor(ctx context.Context, initialLifetime time.Duration) error {
	connection, err := dial(ctx, s.current.endpoint)
	if err != nil {
		return err
	}
	s.state(true)
	active := s.start(ctx, connection, event{}, nil)
	defer func() { active.close() }()
	finished := active.finished
	rotation := time.NewTimer(initialLifetime)
	defer rotation.Stop()
	var ready <-chan replacement
	var cancelProbe context.CancelFunc
	defer func() {
		if ready != nil {
			cancelProbe()
		}
	}()
	due := false
	var timeout <-chan time.Time
	pending := make(map[int]bool)
	changes := s.changes
	serial := 0
	for {
		// Never carry outstanding control replies across connections. Keep the
		// latest watchlist edit queued while probing (at most six seconds).
		if due && ready == nil && len(pending) == 0 {
			probe, cancel := context.WithCancel(ctx)
			cancelProbe = cancel
			ready = prepare(probe, s.current, s.spot)
			changes = nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case err := <-finished:
			if ready == nil {
				return err
			}
			// This was a real interruption, not a planned handover. Keep
			// waiting for the in-flight replacement rather than dialing twice.
			s.state(false)
			finished = nil
		case <-rotation.C:
			due = true
		case <-active.shutdown:
			due = true
		case next := <-ready:
			cancelProbe()
			ready, changes, due = nil, s.changes, false
			if next.err != nil {
				if finished == nil {
					return next.err
				}
				log.Printf("%s rotation failed, retaining current feed: %v", s.channel, next.err)
				rotation.Reset(10 * time.Second)
				continue
			}
			// Preserve a disconnect that raced with readiness.
			select {
			case <-finished:
				s.state(false)
			default:
			}
			active.close()
			s.state(true)
			active = s.start(ctx, next.conn, next.first, active)
			finished = active.finished
			rotation.Reset(lifetime())
		case <-timeout:
			return errors.New("stream acknowledgement timeout")
		case id := <-active.replies:
			if !pending[id] {
				return errors.New("unknown stream acknowledgement")
			}
			delete(pending, id)
			if len(pending) == 0 {
				s.state(true)
				timeout = nil
				changes = s.changes
			}
		case next := <-changes:
			before := s.current.endpoint
			s.current = next // Reconnect with the desired list on any error.
			for _, cmd := range []struct {
				method string
				params []string
			}{
				{"UNSUBSCRIBE", streamDifference(before, next.endpoint)},
				{"SUBSCRIBE", streamDifference(next.endpoint, before)},
			} {
				if len(cmd.params) == 0 {
					continue
				}
				serial++
				active.SetWriteDeadline(time.Now().Add(3 * time.Second))
				if err := active.WriteJSON(map[string]any{"method": cmd.method, "params": cmd.params, "id": serial}); err != nil {
					return err
				}
				pending[serial] = true
			}
			if len(pending) > 0 {
				changes = nil
				timeout = time.After(5 * time.Second)
			}
		}
	}
}

func (s *socket) reconnect(ctx context.Context) {
	base, _, _ := strings.Cut(s.current.endpoint, "?")
	delay := time.Second
	for ctx.Err() == nil {
		start := time.Now()
		err := s.feed(ctx)
		if ctx.Err() != nil {
			return
		}
		s.state(false)
		if time.Since(start) > time.Minute {
			delay = time.Second
		}
		log.Printf("%s reconnect in %s: %v", base, delay, err)
		select {
		case <-ctx.Done():
			return
		case next := <-s.changes:
			s.current = next
		case <-time.After(delay):
		}
		delay = min(60*time.Second, delay*2)
	}
}

type worker struct {
	cancel   context.CancelFunc
	changes  chan subscription
	endpoint string
}

func supervise(ctx context.Context, symbols []string, watches <-chan []string, updates chan<- event) {
	channels := []string{"futures:book", "futures:market", "spot:market", "futures:klines"}
	var layout slots
	workers := make(map[int]worker)
	var group sync.WaitGroup
	defer func() {
		for _, item := range workers {
			item.cancel()
		}
		group.Wait()
		close(updates)
	}()
	for {
		groups := layout.reconcile(symbols)
		for id, item := range workers {
			if len(groups[id/4]) == 0 {
				item.cancel()
				delete(workers, id)
			}
		}
		for index, symbols := range groups {
			for j, endpoint := range streamURLs(symbols) {
				id := index*4 + j
				next := subscription{endpoint, symbols}
				item, ok := workers[id]
				if !ok {
					child, cancel := context.WithCancel(ctx)
					item = worker{cancel, make(chan subscription, 1), endpoint}
					client := &socket{channels[j], strings.HasPrefix(endpoint, spotMarket), 25 * time.Second, updates, item.changes, next}
					group.Add(1)
					go func() { defer group.Done(); client.reconnect(child) }()
				} else if item.endpoint != endpoint {
					// Collapse stale edits while a connection awaits acknowledgement.
					select {
					case <-item.changes:
					default:
					}
					item.changes <- next
					item.endpoint = endpoint
				}
				workers[id] = item
			}
		}
		select {
		case <-ctx.Done():
			return
		case next, ok := <-watches:
			if !ok {
				return
			}
			symbols = next
		}
	}
}

func watch(ctx context.Context, input io.Reader, changes chan<- []string) {
	defer close(changes)
	scanner := bufio.NewScanner(input)
	for scanner.Scan() {
		var symbols []string
		if err := json.Unmarshal(scanner.Bytes(), &symbols); err != nil || symbols == nil || !validList(symbols) {
			log.Print("invalid watchlist change")
			continue
		}
		select {
		case changes <- symbols:
		case <-ctx.Done():
			return
		}
	}
}

func writeBatches(updates <-chan event, output *json.Encoder, interval time.Duration) error {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	batch := make([]event, 0, 2048)
	for {
		select {
		case update, ok := <-updates:
			if !ok {
				if len(batch) > 0 {
					return output.Encode(batch)
				}
				return nil
			}
			batch = append(batch, update)
			if len(batch) < cap(batch) {
				continue
			}
		case <-ticker.C:
			// Empty batches wake the Python watchlist and shutdown loop even
			// when all connections are idle or temporarily unavailable.
		}
		if err := output.Encode(batch); err != nil {
			return err
		}
		batch = batch[:0]
	}
}

func main() {
	symbols := os.Args[1:]
	managed := len(symbols) > 0 && symbols[0] == "--watch"
	if managed {
		symbols = symbols[1:]
	}
	if len(symbols) == 0 || !validList(symbols) {
		log.Fatal("expected 1 to 32 unique USDT contracts")
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	updates := make(chan event, 16384)
	var watches chan []string
	if managed {
		watches = make(chan []string)
		go watch(ctx, os.Stdin, watches)
	}
	go supervise(ctx, symbols, watches, updates)
	if err := writeBatches(updates, json.NewEncoder(os.Stdout), 250*time.Millisecond); err != nil {
		log.Fatal(err)
	}
}
