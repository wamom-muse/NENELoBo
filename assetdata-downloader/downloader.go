package main

import (
    "encoding/json"
    "log"
    "fmt"
    "io"
    "net/http"
    "os"
    "strings"
    "time"
)

func main() {
    urls := []string{
        "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/refs/heads/main/musics.json",
        "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/refs/heads/main/musicDifficulties.json",
        "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/refs/heads/main/musicArtists.json",
        "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/refs/heads/main/limitedTimeMusics.json",
        "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/refs/heads/main/musicTags.json",
        "https://raw.githubusercontent.com/Sekai-World/sekai-master-db-diff/refs/heads/main/musicCollaborations.json",
    }

    dir := "/app/assets"
    if err := os.MkdirAll(dir, os.ModePerm); err != nil {
        log.Fatalf("ディレクトリの作成に失敗しました: %v", err)
    }

    // Bumpガチャ連動用の軽量カタログ生成（ETagで再ダウンロードを避ける）
    catalog := newCatalogUpdater()

    // 共通の実行ロジックを関数化して呼び出す
    runUpdateProcess := func() {
        allDownloaded := true
        for _, url := range urls {
            filename := dir + "/" + getFileName(url)
            if err := downloadJSON(url, filename); err != nil {
                log.Printf("ダウンロード失敗 (%s): %v", url, err)
                allDownloaded = false
            }
        }
        // ジャケット画像の同期（曲名判定用。失敗しても本処理は止めない）
        syncJackets(dir + "/musics.json")
        // ガチャカタログ生成（失敗しても本処理は止めない。
        // bot 側が鮮度を見て絵文字抽選へフォールバックする）
        if err := catalog.update(dir, time.Now()); err != nil {
            log.Printf("ガチャカタログ生成失敗: %v", err)
        }
        if allDownloaded {
            triggerPythonUpdate()
        }
    }

    // 1. 起動時に即時実行（これで Python 側が動き出す）
    log.Println("起動時の初回チェックを開始します...")
    runUpdateProcess()

    // 2. 定期実行ループ
    lastExecutedHour := -1
    for {
        now := time.Now().In(time.FixedZone("Asia/Tokyo", 9*60*60))
        
        // 「0分」かつ「今の一時間でまだ実行していない」場合に実行
        if now.Minute() == 0 && now.Hour() != lastExecutedHour {
            log.Printf("%d:00 の定期更新を開始します...", now.Hour())
            runUpdateProcess()
            lastExecutedHour = now.Hour()
        }
        
        time.Sleep(30 * time.Second) // 30秒ごとにチェック
    }
}

func triggerPythonUpdate() {
    // コンテナ名（song-pronu）とポートを指定
    url := "http://song-pronu:53749/update"

    // タイムアウトを設定したクライアント
    client := &http.Client{Timeout: 10 * time.Second}

    resp, err := client.Post(url, "application/json", nil)
    if err != nil {
        log.Printf("Python側への通知に失敗しました: %v", err)
        return
    }
    defer resp.Body.Close()

    if resp.StatusCode == http.StatusAccepted || resp.StatusCode == http.StatusOK {
        log.Println("Python側に更新通知を送信しました")
    } else {
        log.Printf("Python側がエラーを返しました: ステータス %d", resp.StatusCode)
    }
}

func getFileName(url string) string {
    // URLからファイル名を取得
    parts := strings.Split(url, "/")
    return parts[len(parts)-1]
}

func downloadJSON(url string, filepath string) error {
    response, err := http.Get(url)
    if err != nil {
        return err
    }
    defer response.Body.Close()

    // ステータスコードのチェック
    if response.StatusCode != http.StatusOK {
        return fmt.Errorf("ダウンロード失敗: ステータスコード %d", response.StatusCode)
    }

    file, err := os.Create(filepath)
    if err != nil {
        return err
    }
    defer file.Close()

    if _, err := io.Copy(file, response.Body); err != nil {
        return err
    }

    return nil
}

type musicEntry struct {
    AssetbundleName string `json:"assetbundleName"`
}

// syncJackets は musics.json に載っている全曲のジャケット画像を
// /app/assets/jackets/ に用意する。既にあるものは飛ばし、
// 失敗しても次回のサイクルで再試行する。
func syncJackets(musicsPath string) {
    data, err := os.ReadFile(musicsPath)
    if err != nil {
        log.Printf("ジャケット同期: musics.json の読み込みに失敗しました: %v", err)
        return
    }
    var musics []musicEntry
    if err := json.Unmarshal(data, &musics); err != nil {
        log.Printf("ジャケット同期: musics.json の解析に失敗しました: %v", err)
        return
    }

    dir := "/app/assets/jackets"
    if err := os.MkdirAll(dir, os.ModePerm); err != nil {
        log.Printf("ジャケット同期: ディレクトリの作成に失敗しました: %v", err)
        return
    }

    client := &http.Client{Timeout: 30 * time.Second}
    downloaded, skipped, failed := 0, 0, 0
    for _, m := range musics {
        if m.AssetbundleName == "" {
            continue
        }
        dest := dir + "/" + m.AssetbundleName + ".png"
        if _, err := os.Stat(dest); err == nil {
            skipped++
            continue
        }
        url := "https://storage.sekai.best/sekai-jp-assets/music/jacket/" +
            m.AssetbundleName + "/" + m.AssetbundleName + ".png"
        if err := downloadFile(client, url, dest); err != nil {
            log.Printf("ジャケット取得失敗 (%s): %v", m.AssetbundleName, err)
            failed++
            continue
        }
        downloaded++
        time.Sleep(100 * time.Millisecond)
    }
    log.Printf("ジャケット同期完了: 新規 %d 件 / 既存 %d 件 / 失敗 %d 件", downloaded, skipped, failed)
}

// downloadFile は URL の内容を dest に保存する（一時ファイルを経由し、
// 途中失敗で中途半端なファイルを残さない）。
func downloadFile(client *http.Client, url string, dest string) error {
    resp, err := client.Get(url)
    if err != nil {
        return err
    }
    defer resp.Body.Close()

    if resp.StatusCode != http.StatusOK {
        return fmt.Errorf("ダウンロード失敗: ステータスコード %d", resp.StatusCode)
    }

    tmp := dest + ".tmp"
    file, err := os.Create(tmp)
    if err != nil {
        return err
    }
    if _, err := io.Copy(file, resp.Body); err != nil {
        file.Close()
        os.Remove(tmp)
        return err
    }
    if err := file.Close(); err != nil {
        os.Remove(tmp)
        return err
    }
    return os.Rename(tmp, dest)
}
