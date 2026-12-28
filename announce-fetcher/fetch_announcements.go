package main

// ゲーム内お知らせ（userInformations.json）を JSON で返すだけの
// ステートレスな fetcher。既読管理は bot 側がカーソル
// （処理済み startAt）と処理済みID記録で行うため、ここでは
// last_check を進めない。bot が落ちている間・投稿に失敗した
// お知らせも、次回取得で再び返る（冪等性は bot 側で担保する）。
//
// GET /announcements?since=<startAt のミリ秒>&limit=<最大件数>
// 応答: {"announcements":[{id,title,startAt,browseType,path}...],
//        "serverTime":<ミリ秒>}
// since より後・現在時刻以前のお知らせを startAt 昇順で返す。

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"sort"
	"strconv"
	"time"
)

const defaultDataURL = "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/main/userInformations.json"

var dataURL = func() string {
	if v := os.Getenv("ANNOUNCEMENT_DATA_URL"); v != "" {
		return v
	}
	return defaultDataURL
}()

// 上流 userInformations.json の1件。id は安定IDとして使う。
type rawAnnouncement struct {
	ID         int64  `json:"id"`
	Title      string `json:"title"`
	StartAt    int64  `json:"startAt"`
	BrowseType string `json:"browseType"`
	Path       string `json:"path"`
}

// bot へ返す1件。id は文字列に統一する。
type Announcement struct {
	ID         string `json:"id"`
	Title      string `json:"title"`
	StartAt    int64  `json:"startAt"`
	BrowseType string `json:"browseType"`
	Path       string `json:"path"`
}

type announcementsResponse struct {
	Announcements []Announcement `json:"announcements"`
	ServerTime    int64          `json:"serverTime"`
}

// stableID は上流 id があればそれを、無ければ内容ハッシュを使う。
func stableID(item rawAnnouncement) string {
	if item.ID != 0 {
		return strconv.FormatInt(item.ID, 10)
	}
	sum := sha256.Sum256([]byte(fmt.Sprintf(
		"%d|%s|%s|%s", item.StartAt, item.Title, item.BrowseType, item.Path)))
	return "sha256:" + hex.EncodeToString(sum[:])
}

// selectAnnouncements は since より後・nowMs 以前のお知らせを
// startAt 昇順（同時刻は id 順）で最大 limit 件返す純粋関数。
func selectAnnouncements(items []rawAnnouncement, sinceMs, nowMs int64, limit int) []Announcement {
	selected := []Announcement{}
	for _, item := range items {
		if item.Title == "" || item.StartAt <= sinceMs || item.StartAt > nowMs {
			continue
		}
		selected = append(selected, Announcement{
			ID:         stableID(item),
			Title:      item.Title,
			StartAt:    item.StartAt,
			BrowseType: item.BrowseType,
			Path:       item.Path,
		})
	}
	sort.Slice(selected, func(i, j int) bool {
		if selected[i].StartAt != selected[j].StartAt {
			return selected[i].StartAt < selected[j].StartAt
		}
		return selected[i].ID < selected[j].ID
	})
	if limit > 0 && len(selected) > limit {
		selected = selected[:limit]
	}
	return selected
}

func fetchUpstream(url string) ([]rawAnnouncement, error) {
	client := &http.Client{Timeout: 30 * time.Second}
	resp, err := client.Get(url)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("upstream status %d", resp.StatusCode)
	}
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, err
	}
	var items []rawAnnouncement
	if err := json.Unmarshal(body, &items); err != nil {
		return nil, err
	}
	return items, nil
}

func fetchAnnouncements(w http.ResponseWriter, r *http.Request) {
	sinceMs, _ := strconv.ParseInt(r.URL.Query().Get("since"), 10, 64)
	limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
	if limit <= 0 || limit > 200 {
		limit = 50
	}
	nowMs := time.Now().UnixMilli()

	items, err := fetchUpstream(dataURL)
	if err != nil {
		log.Printf("お知らせ取得に失敗: %v", err)
		http.Error(w, "お知らせ取得に失敗しました", http.StatusBadGateway)
		return
	}

	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(announcementsResponse{
		Announcements: selectAnnouncements(items, sinceMs, nowMs, limit),
		ServerTime:    nowMs,
	})
}

func main() {
	http.HandleFunc("/announcements", fetchAnnouncements)
	log.Fatal(http.ListenAndServe(":5000", nil))
}
