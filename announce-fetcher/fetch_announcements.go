package main

import (
	"encoding/json"
	"fmt"
	"io/ioutil"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

const (
	dataURL = "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/main/userInformations.json"
)

// lastCheckFile はコンテナ再作成後も残るよう、データボリューム上のパスを使う。
// 以前は相対パス "last_check.txt" で、WORKDIR (/app) 直下に書かれていたため
// 再作成のたびに状態が消え、停止中のお知らせを取りこぼしていた。
var lastCheckFile = func() string {
	if v := os.Getenv("LAST_CHECK_FILE"); v != "" {
		return v
	}
	return "/app/data/last_check.txt"
}()

type Announcement struct {
	Title      string `json:"title"`
	StartAt    int64  `json:"startAt"`
	BrowseType string `json:"browseType"`
	Path       string `json:"path"`
}

func getLastCheckTime() int64 {
	if _, err := os.Stat(lastCheckFile); err == nil {
		data, err := ioutil.ReadFile(lastCheckFile)
		if err == nil {
			var t int64
			fmt.Sscanf(string(data), "%d", &t)
			return t
		}
	}

	now := time.Now().Unix()
	saveLastCheckTime(now)
	return now
}

func saveLastCheckTime(t int64) {
	if dir := filepath.Dir(lastCheckFile); dir != "." {
		if err := os.MkdirAll(dir, 0755); err != nil {
			log.Printf("last_check のディレクトリ作成に失敗: %v", err)
			return
		}
	}
	if err := ioutil.WriteFile(lastCheckFile, []byte(fmt.Sprintf("%d", t)), 0644); err != nil {
		log.Printf("last_check の保存に失敗: %v", err)
	}
}

func fetchAnnouncements(w http.ResponseWriter, r *http.Request) {
	lastCheck := getLastCheckTime()
	currentTime := time.Now().Unix()

	resp, err := http.Get(dataURL)
	if err != nil {
		http.Error(w, fmt.Sprintf("エラー: %v", err), http.StatusInternalServerError)
		return
	}
	defer resp.Body.Close()

	body, err := ioutil.ReadAll(resp.Body)
	if err != nil {
		http.Error(w, fmt.Sprintf("エラー: %v", err), http.StatusInternalServerError)
		return
	}

	var announcements []Announcement
	if err := json.Unmarshal(body, &announcements); err != nil {
		http.Error(w, fmt.Sprintf("エラー: %v", err), http.StatusInternalServerError)
		return
	}

	var newAnnouncements []string

	for _, item := range announcements {
		startAtSeconds := item.StartAt / 1000

		if startAtSeconds >= lastCheck && startAtSeconds <= currentTime {
			if item.BrowseType == "internal" {
				newAnnouncements = append(newAnnouncements, item.Title)
			} else if item.BrowseType == "external" {
				newAnnouncements = append(newAnnouncements, fmt.Sprintf("[%s](%s)", item.Title, item.Path))
			}
		}
	}

	if len(newAnnouncements) > 0 {
		saveLastCheckTime(currentTime)
		for _, a := range newAnnouncements {
			fmt.Fprintln(w, a)
		}
		return
	}

	fmt.Fprintln(w, "新しいお知らせはありません。")
}

func main() {
	http.HandleFunc("/announcements", fetchAnnouncements)
	log.Fatal(http.ListenAndServe(":5000", nil))
}