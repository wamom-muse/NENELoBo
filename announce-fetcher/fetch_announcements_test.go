package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestSelectAnnouncements(t *testing.T) {
	items := []rawAnnouncement{
		{ID: 3, Title: "未来", StartAt: 5000, BrowseType: "internal"},
		{ID: 1, Title: "古い", StartAt: 1000, BrowseType: "internal"},
		{ID: 2, Title: "新しい", StartAt: 3000, BrowseType: "external", Path: "https://example.com"},
		{ID: 4, Title: "同時刻", StartAt: 3000, BrowseType: "internal"},
		{Title: "", StartAt: 3000, BrowseType: "internal"},
	}
	got := selectAnnouncements(items, 1000, 4000, 50)
	if len(got) != 2 {
		t.Fatalf("件数が違う: %d (%+v)", len(got), got)
	}
	if got[0].ID != "2" || got[1].ID != "4" {
		t.Fatalf("順序が違う: %+v", got)
	}
	if got[0].Path != "https://example.com" {
		t.Fatalf("path が落ちている: %+v", got[0])
	}
}

func TestSelectAnnouncementsLimitAndHashID(t *testing.T) {
	items := []rawAnnouncement{
		{Title: "idなし1", StartAt: 2000, BrowseType: "internal"},
		{Title: "idなし2", StartAt: 3000, BrowseType: "internal"},
	}
	got := selectAnnouncements(items, 0, 4000, 1)
	if len(got) != 1 {
		t.Fatalf("limit が効いていない: %+v", got)
	}
	if got[0].ID == "" || got[0].ID == "0" {
		t.Fatalf("ハッシュIDが付いていない: %+v", got[0])
	}
	// 同じ内容なら同じIDになる（安定性）
	again := selectAnnouncements(items, 0, 4000, 1)
	if again[0].ID != got[0].ID {
		t.Fatalf("IDが安定していない: %s vs %s", got[0].ID, again[0].ID)
	}
}

func TestFetchAnnouncementsHandler(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(
		func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.Write([]byte(`[
				{"id": 10, "title": "楽曲「テスト」追加！", "startAt": 1000, "browseType": "internal", "path": ""},
				{"id": 11, "title": "未来のお知らせ", "startAt": 9999999999999, "browseType": "internal", "path": ""}
			]`))
		}))
	defer upstream.Close()
	original := dataURL
	dataURL = upstream.URL
	defer func() { dataURL = original }()

	req := httptest.NewRequest("GET", "/announcements?since=0", nil)
	rec := httptest.NewRecorder()
	fetchAnnouncements(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d", rec.Code)
	}
	var body announcementsResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("JSONでない: %v", err)
	}
	if len(body.Announcements) != 1 || body.Announcements[0].ID != "10" {
		t.Fatalf("未来分が混ざっているか件数が違う: %+v", body.Announcements)
	}
	if body.ServerTime <= 0 {
		t.Fatalf("serverTime が無い")
	}
}
