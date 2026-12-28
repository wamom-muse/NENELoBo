# --- Build stage ---
FROM golang:1.25.4-alpine AS builder

WORKDIR /app

COPY go.mod ./
RUN go mod download

# アプリ本体をコピー
COPY . .

# バイナリ作成（静的リンク）
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o app .

# --- Runtime stage ---
FROM alpine:latest

WORKDIR /app

# ビルドしたバイナリをコピー
COPY --from=builder /app/app /app/app

EXPOSE 5000

ENTRYPOINT ["/app/app"]
