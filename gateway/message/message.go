// Package message reads what the gateway needs to know of a mail.
package message

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"

	gomessage "github.com/emersion/go-message"
	_ "github.com/emersion/go-message/charset" // subjects and texts that are not UTF-8
	"github.com/emersion/go-message/mail"
)

type Seen struct {
	ID      string
	Subject string
	// Content is the same for two copies of a mail that an app put together twice: it covers the subject and every
	// decoded part, and leaves out what changes from one attempt to the next, such as the date and the boundaries.
	Content string
}

func Read(raw []byte) Seen {
	sum := sha256.New()
	e, err := gomessage.Read(bytes.NewReader(raw))
	if e == nil || (err != nil && !gomessage.IsUnknownCharset(err) && !gomessage.IsUnknownEncoding(err)) {
		sum.Write(raw)
		return Seen{Content: hex.EncodeToString(sum.Sum(nil))}
	}
	h := mail.Header{Header: e.Header}
	id, _ := h.MessageID()
	if id == "" {
		id = h.Get("Message-Id")
	}
	subject, err := h.Subject()
	if err != nil {
		subject = h.Get("Subject")
	}
	fmt.Fprintf(sum, "%q\n", subject)
	err = e.Walk(func(path []int, part *gomessage.Entity, err error) error {
		if part == nil {
			return err
		}
		kind, params, _ := part.Header.ContentType()
		_, disposition, _ := part.Header.ContentDisposition()
		fmt.Fprintf(sum, "%v %s %q %q\n", path, kind, params["name"], disposition["filename"])
		if part.MultipartReader() != nil {
			return nil
		}
		_, err = io.Copy(sum, part.Body)
		return err
	})
	if err != nil {
		sum.Write(raw) // unreadable: only the same bytes are the same mail
	}
	return Seen{ID: id, Subject: subject, Content: hex.EncodeToString(sum.Sum(nil))}
}
