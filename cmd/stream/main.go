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

type envelope struct {
	Stream string          `json:"stream"`
	Data   json.RawMessage `json:"data"`
}

type event struct {
	Symbol string          `json:"symbol"`
	Kind   string          `json:"kind"`
	Data   json.RawMessage `json:"data"`
}

func feed(ctx context.Context, endpoint string, spot bool, updates chan<- event) error {
	connection, response, err := websocket.DefaultDialer.DialContext(ctx, endpoint, nil)
	if err != nil {
		if response != nil {
			response.Body.Close()
		}
		return err
	}
	defer connection.Close()
	connection.SetReadLimit(2 << 20)
	for {
		connection.SetReadDeadline(time.Now().Add(25 * time.Second))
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

func reconnect(ctx context.Context, base string, symbols []string, streams []string, updates chan<- event) {
	var names []string
	for _, symbol := range symbols {
		for _, stream := range streams {
			names = append(names, strings.ToLower(symbol)+"@"+stream)
		}
	}
	delay := time.Second
	for ctx.Err() == nil {
		start := time.Now()
		err := feed(ctx, base+strings.Join(names, "/"), strings.Contains(base, "//stream."), updates)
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
	go reconnect(ctx, "wss://fstream.binance.com/public/stream?streams=", symbols, []string{"bookTicker", "depth20@500ms"}, updates)
	go reconnect(ctx, "wss://fstream.binance.com/market/stream?streams=", symbols, []string{"ticker", "markPrice@1s", "kline_1m", "aggTrade", "forceOrder"}, updates)
	go reconnect(ctx, "wss://stream.binance.com:443/stream?streams=", symbols,
		[]string{"bookTicker", "depth20@1000ms", "ticker", "kline_1m", "aggTrade"}, updates)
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
