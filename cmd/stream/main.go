package main

import (
	"context"
	"encoding/json"
	"log"
	"os"
	"os/signal"
	"regexp"
	"strings"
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
	Symbol string          `json:"symbol"`
	Kind   string          `json:"kind"`
	Data   json.RawMessage `json:"data"`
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

func feed(ctx context.Context, endpoint string, spot bool, idleTimeout time.Duration, updates chan<- event) error {
	connection, response, err := websocket.DefaultDialer.DialContext(ctx, endpoint, nil)
	if err != nil {
		if response != nil {
			response.Body.Close()
		}
		return err
	}
	defer connection.Close()
	stop := context.AfterFunc(ctx, func() { connection.Close() })
	defer stop()
	connection.SetReadLimit(2 << 20)
	for {
		if err := connection.SetReadDeadline(time.Now().Add(idleTimeout)); err != nil {
			return err
		}
		var message envelope
		if err := connection.ReadJSON(&message); err != nil {
			return err
		}
		parts := strings.Split(message.Stream, "@")
		if len(parts) < 2 {
			continue
		}
		kind := parts[1]
		if spot {
			kind = "spot_" + kind
		}
		select {
		case updates <- event{strings.ToUpper(parts[0]), kind, message.Data}:
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

func reconnect(ctx context.Context, endpoint string, idleTimeout time.Duration, updates chan<- event) {
	base, _, _ := strings.Cut(endpoint, "?")
	spot := strings.HasPrefix(endpoint, spotMarket)
	delay := time.Second
	for ctx.Err() == nil {
		start := time.Now()
		err := feed(ctx, endpoint, spot, idleTimeout, updates)
		if ctx.Err() != nil {
			return
		}
		if time.Since(start) > time.Minute {
			delay = time.Second
		}
		log.Printf("%s reconnect in %s: %v", base, delay, err)
		select {
		case <-ctx.Done():
			return
		case <-time.After(delay):
		}
		delay = min(60*time.Second, delay*2)
	}
}

func main() {
	symbols := os.Args[1:]
	valid := regexp.MustCompile(`^[A-Z0-9]{1,32}USDT$`)
	if len(symbols) == 0 || len(symbols) > 32 {
		log.Fatal("expected 1 to 32 USDT contracts")
	}
	for _, symbol := range symbols {
		if !valid.MatchString(symbol) {
			log.Fatal("invalid contract")
		}
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer stop()
	updates := make(chan event, 16384)
	for _, endpoint := range streamURLs(symbols) {
		go reconnect(ctx, endpoint, 25*time.Second, updates)
	}
	ticker := time.NewTicker(250 * time.Millisecond)
	defer ticker.Stop()
	output := json.NewEncoder(os.Stdout)
	batch := make([]event, 0, 2048)
	flush := func() {
		if len(batch) == 0 {
			return
		}
		if err := output.Encode(batch); err != nil {
			log.Fatal(err)
		}
		batch = batch[:0]
	}
	for {
		select {
		case <-ctx.Done():
			flush()
			return
		case update := <-updates:
			batch = append(batch, update)
			if len(batch) >= cap(batch) {
				flush()
			}
		case <-ticker.C:
			flush()
		}
	}
}
