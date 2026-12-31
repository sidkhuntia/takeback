# A host service's program runs on the worker itself and would load the worker's libraries, so it is static.
FROM golang:1.27 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/ ./cmd/...

FROM scratch
COPY --from=build /out/takeback-gateway /takeback-gateway
COPY --from=build /out/outside /outside
ENTRYPOINT ["/takeback-gateway"]
